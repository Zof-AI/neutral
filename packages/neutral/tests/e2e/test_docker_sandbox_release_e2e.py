"""Docker sandboxes are paused to make room, and woken, on a real daemon under gVisor.

The server, its credential proxy, the boxes and the runners in them are real; a mock model
answers through the proxy, so nothing needs a key. Needs a host image holding this checkout:
set ``DOCKER_BOX_E2E_IMAGE`` to it, on a disposable machine whose Docker has ``runsc``.
``DOCKER_BOX_E2E_RESTART_DAEMON=1`` also runs the test that restarts Docker.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from tests._helpers.polling import poll_until
from tests._helpers.server_runner import ServerRunner, server_runner
from tests._helpers.session import bundle_files, post_session_bundle
from tests.e2e.conftest import configure_mock_llm, release_mock_gate, set_fallback_mock_llm
from zof_neutral.onboarding.sandboxes import docker as docker_sbx
from zof_neutral.onboarding.sandboxes.docker import (
    DockerSandboxError,
    DockerSandboxLauncher,
    HttpDockerEngine,
    _probe_command,
)
from zof_neutral.onboarding.sandboxes.types import SANDBOXES_BUSY_MESSAGE
from zof_neutral.server.idle_sandboxes import SANDBOX_PAUSED_CODE
from zof_neutral.stores.host_store import HostStore

_IMAGE = os.environ.get("DOCKER_BOX_E2E_IMAGE", "")

pytestmark = [
    pytest.mark.posix_only,
    pytest.mark.timeout(900, method="signal"),
    pytest.mark.skipif(not _IMAGE, reason="needs DOCKER_BOX_E2E_IMAGE and a runsc Docker"),
]

# The real rules are five minutes and an hour; everything else about them is unchanged.
_MIN_IDLE_S, _MIN_IDLE_WITH_PROGRAMS_S = 10, 75
# Files that make the server wait at a step of a stop, for tests that interfere there.
_BEFORE_STOP, _MID_STOP = "before-stop", "mid-stop"
_SERVER = f"""
import os, pathlib, time
from zof_neutral.onboarding.sandboxes.docker import DockerSandboxLauncher as Launcher
from zof_neutral.server import idle_sandboxes

idle_sandboxes._MIN_IDLE_S = idle_sandboxes._HANDOVER_S = {_MIN_IDLE_S}
idle_sandboxes._MIN_IDLE_WITH_PROGRAMS_S = {_MIN_IDLE_WITH_PROGRAMS_S}
holds = pathlib.Path(os.environ["BOX_HOLDS"])

def held(name, step):
    def run(self, sandbox_id):
        if (holds / name).exists():
            (holds / (name + ".reached")).touch()
            while (holds / name).exists():
                time.sleep(0.1)
        return step(self, sandbox_id)
    return run

Launcher.stop = held("{_BEFORE_STOP}", Launcher.stop)
Launcher._power_off_best_effort = held("{_MID_STOP}", Launcher._power_off_best_effort)
from zof_neutral.cli import cli
cli()
"""


def _docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True)
    assert done.returncode == 0, f"docker {args[0]}: {done.stderr}"
    return done.stdout.strip()


def _remove_all(instance: str) -> None:
    label = f"label=neutral.zof.ai/instance={instance}"
    for kind, remove in (
        (["ps", "-aq"], ["rm", "-f"]),
        (["volume", "ls", "-q"], ["volume", "rm", "-f"]),
        (["network", "ls", "-q"], ["network", "rm"]),
    ):
        if found := _docker(*kind, "--filter", label).split():
            _docker(*remove, *found)


class _Boxes:
    """One server with *slots* sandboxes, and the sessions a test makes on it."""

    def __init__(self, stack: ServerRunner, client: httpx.Client, mock: str, holds: Path) -> None:
        self.stack, self.client, self.mock, self.holds = stack, client, mock, holds

    def create(self, **agent: Any) -> str:
        """Start a session on its own sandbox, without waiting for it."""
        model = agent.pop("model", None) or f"mock-{uuid.uuid4().hex[:8]}"
        set_fallback_mock_llm(self.mock, model, "Done.")
        spec = {
            "name": f"agent-{uuid.uuid4().hex[:8]}",
            "prompt": "You are a test agent.",
            "executor": {"harness": "openai-agents", "model": model},
            "os_env": {"type": "caller_process", "cwd": ".", "sandbox": {"type": "none"}},
            **agent,
        }
        created = post_session_bundle(
            self.client.post,
            "/v1/sessions",
            bundle_files({f"{spec['name']}.yaml": yaml.safe_dump(spec).encode()}),
            metadata={"host_type": "managed"},
        )
        assert created.status_code in (200, 201), created.text
        return str(created.json()["session_id"])

    def session(self, **agent: Any) -> str:
        """A session whose agent has answered once from inside its sandbox."""
        session_id = self.create(**agent)
        self.say(session_id)
        return session_id

    def snapshot(self, session_id: str) -> dict[str, Any]:
        response = self.client.get(f"/v1/sessions/{session_id}")
        response.raise_for_status()
        return response.json()

    def items(self, session_id: str) -> list[dict[str, Any]]:
        response = self.client.get(f"/v1/sessions/{session_id}/items", params={"limit": 100})
        response.raise_for_status()
        return [{**item, **(item.get("data") or {})} for item in response.json()["data"]]

    def replies(self, session_id: str) -> int:
        return sum(
            item.get("type") == "message" and item.get("role") == "assistant"
            for item in self.items(session_id)
        )

    def post(self, session_id: str, text: str = "Go on.") -> httpx.Response:
        content = [{"type": "input_text", "text": text}]
        return self.client.post(
            f"/v1/sessions/{session_id}/events",
            json={"type": "message", "data": {"role": "user", "content": content}},
            timeout=300,
        )

    def say(self, session_id: str, text: str = "Go on.") -> None:
        """Send a message and wait for the agent's answer."""
        before = self.replies(session_id)
        sent = self.post(session_id, text)
        assert sent.status_code < 300, f"{sent.status_code} {sent.text}\n{self.logs()}"
        self.until(lambda: self.replies(session_id) > before, "the agent to answer", 240)
        self.until(lambda: self.snapshot(session_id)["status"] == "idle", "the turn to end")

    def shell(self, session_id: str, command: str, timeout: int = 60) -> str:
        response = self.client.post(
            f"/v1/sessions/{session_id}/resources/environments/default/shell",
            json={"command": command, "timeout": timeout},
            timeout=timeout + 30,
        )
        assert response.status_code == 200, response.text
        body = response.json()
        assert body["exit_code"] == 0, body
        return str(body["stdout"])

    def box(self, session_id: str) -> str:
        host = HostStore(self.stack.database_uri).get_host(self.snapshot(session_id)["host_id"])
        assert host is not None and host.sandbox_id is not None
        return host.sandbox_id

    def inspect(self, box: str) -> dict[str, Any]:
        return json.loads(_docker("inspect", box))[0]

    def running(self, box: str) -> bool:
        return self.inspect(box)["State"]["Status"] == "running"

    def notices(self, session_id: str) -> int:
        return sum(item.get("code") == SANDBOX_PAUSED_CODE for item in self.items(session_id))

    def refused(self) -> None:
        """A new session finds every sandbox in use."""
        session_id = self.create()

        def busy() -> bool:
            status = self.snapshot(session_id).get("sandbox_status") or {}
            assert status.get("stage") != "ready", "a sandbox started over the limit"
            return status.get("error") == SANDBOXES_BUSY_MESSAGE

        self.until(busy, "the launch to be refused")

    def until(self, check: Callable[[], object], what: str, timeout_s: float = 120) -> None:
        try:
            poll_until(check, timeout_s=timeout_s)
        except AssertionError:
            raise AssertionError(f"waited {timeout_s:g}s for {what}\n{self.logs()}") from None

    def logs(self) -> str:
        """The end of the server's log and of each box's, for a failure message."""
        parts = [self.stack.log_path("server").read_text(errors="replace")[-6000:]]
        for name in _docker("ps", "-a", "--format", "{{.Names}} {{.Status}}").splitlines():
            done = subprocess.run(
                ["docker", "logs", "--tail", "30", name.split()[0]],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            parts.append(f"--- {name}\n{done.stdout[-3000:]}")
        return "\n".join(parts)

    @contextmanager
    def held(self, step: str) -> Iterator[None]:
        (self.holds / step).touch()
        try:
            yield
        finally:
            (self.holds / step).unlink(missing_ok=True)

    def reached(self, step: str) -> bool:
        return (self.holds / f"{step}.reached").exists()


@pytest.fixture
def boxes(
    request: pytest.FixtureRequest, tmp_path: Path, isolated_mock_llm_server_url: str
) -> Iterator[_Boxes]:
    instance = f"e2e-{uuid.uuid4().hex[:8]}"
    holds = tmp_path / "holds"
    holds.mkdir()
    config = tmp_path / "server.yaml"

    slots, network = request.param if isinstance(request.param, tuple) else (request.param, "none")

    def write(port: int) -> None:
        provider = {
            "kind": "key",
            "default": True,
            "openai": {
                "base_url": f"{isolated_mock_llm_server_url}/v1",
                "api_key_ref": "env:BOX_E2E_MODEL_KEY",
            },
        }
        sandbox = {
            "provider": "docker",
            "server_url": f"http://host.docker.internal:{port}",
            "host_config": {"providers": {"mock": provider}},
            "docker": {
                "image": _IMAGE,
                "runtime": "runsc",
                "instance": instance,
                "network": network,
                "max_concurrent": slots,
                "cpus": 1,
                "memory_mb": 2048,
            },
        }
        config.write_text(yaml.safe_dump({"sandbox": sandbox}))

    write(0)
    root = tmp_path / "stack"
    try:
        with server_runner(
            root,
            server_bootstrap=_SERVER,
            server_env={
                "ZOF_NEUTRAL_FEATURES": "session_timers",
                "BOX_HOLDS": str(holds),
                # Set, it admits the helper's own runner only, and no sandbox's.
                "ZOF_NEUTRAL_RUNNER_TUNNEL_TOKEN": None,
                "BOX_E2E_MODEL_KEY": "fake-model-key",
            },
            server_args=["--host", "0.0.0.0", "--config", str(config)],
            wait_ready=False,
        ) as stack:
            # The port is chosen by the helper, so the config that names it comes second.
            write(stack.port)
            stack.restart_server()
            with httpx.Client(
                base_url=stack.base_url,
                trust_env=False,
                timeout=60,
                headers={"x-zof-neutral-background-session-titles": "off"},
            ) as client:
                yield _Boxes(stack, client, isolated_mock_llm_server_url, holds)
    finally:
        _remove_all(instance)


def _slots(count: int) -> pytest.MarkDecorator:
    return pytest.mark.parametrize("boxes", [count], indirect=True, ids=[f"{count}-slots"])


def _let_idle() -> None:
    time.sleep(_MIN_IDLE_S + 2)


def _limits(details: dict[str, Any]) -> dict[str, Any]:
    """Everything that keeps a box in: runtime, user, limits, mounts and network."""
    host = details["HostConfig"]
    names = [
        "Runtime",
        "Memory",
        "MemorySwap",
        "NanoCpus",
        "PidsLimit",
        "ReadonlyRootfs",
        "CapAdd",
        "CapDrop",
        "Devices",
        "PidMode",
        "UsernsMode",
        "SecurityOpt",
        "Privileged",
        "Tmpfs",
        "Ulimits",
        "NetworkMode",
        "IpcMode",
        "ShmSize",
        "Init",
        "RestartPolicy",
    ]
    return {
        **{name: host[name] for name in names},
        "User": details["Config"]["User"],
        "Mounts": sorted(
            (m["Type"], m.get("Name") or m["Source"], m["Destination"]) for m in details["Mounts"]
        ),
        "Networks": sorted(details["NetworkSettings"]["Networks"]),
    }


def _isolation(boxes: _Boxes, session_id: str) -> dict[str, Any]:
    """What a box is allowed, and what a program in it can reach without a proxy."""
    box = boxes.box(session_id)
    probe = _probe_command(
        server_host="host.docker.internal", server_port=boxes.stack.port, egress=False
    )[2]
    # Without the probe's login shell, which would run the broken profile a test saves.
    seen = set(boxes.shell(session_id, probe).split())
    assert seen == {"direct-blocked", "server-reachable"}
    kernel = boxes.shell(session_id, "cat /proc/version")
    gvisor = _docker("run", "--rm", "--runtime=runsc", "--entrypoint=cat", _IMAGE, "/proc/version")
    assert kernel.strip() == gvisor != Path("/proc/version").read_text().strip()
    return {
        "box": _limits(boxes.inspect(box)),
        "gateway": _limits(boxes.inspect(f"{box}-gw")),
    }


def _through_proxy(boxes: _Boxes, session_id: str, target: str) -> str:
    """What the box's own egress proxy answers when asked to connect to *target*."""
    script = f"""
import socket
conn = socket.create_connection(("egress-proxy", 3128), timeout=20)
conn.sendall(b"CONNECT {target} HTTP/1.1\\r\\n\\r\\n")
print(conn.recv(64).split(b" ")[1].decode())
"""
    return boxes.shell(session_id, f"python3 -c {shlex.quote(script)}").strip()


def _box_model(boxes: _Boxes, session_id: str) -> tuple[str, str]:
    """The model address and token this box holds, as reached from the server's machine."""
    config = yaml.safe_load(boxes.shell(session_id, "cat ~/.zof-neutral/config.yaml"))
    model = config["providers"]["mock"]["openai"]
    label = boxes.inspect(boxes.box(session_id))["Config"]["Labels"][
        "neutral.zof.ai/credential-proxy"
    ]
    address = re.search(r"\d+\.\d+\.\d+\.\d+:\d+", label)
    assert address is not None
    path = httpx.URL(model["base_url"]).path.rstrip("/")
    return f"http://{address[0]}{path}/models", str(model["api_key"])


def _model_status(url: str, token: str) -> int | None:
    try:
        return httpx.get(
            url, headers={"Authorization": f"Bearer {token}"}, trust_env=False, timeout=5
        ).status_code
    except httpx.TransportError:
        return None


@_slots(1)
def test_a_paused_box_wakes_as_it_was_with_new_credentials(boxes: _Boxes) -> None:
    session_id = boxes.session()
    box = boxes.box(session_id)
    boxes.shell(
        session_id,
        "git init -q app && echo draft > app/notes.txt && echo gone > /tmp/scratch && "
        "echo 'exit 7' > ~/.bash_profile",
    )
    before = _isolation(boxes, session_id)
    assert before["box"]["Runtime"] == "runsc"
    assert not before["box"]["CapAdd"] and not before["box"]["Devices"]
    old_url, old_token = _box_model(boxes, session_id)
    assert _model_status(old_url, old_token) == 200
    _let_idle()

    other = boxes.session()

    assert not boxes.running(box)
    assert boxes.notices(session_id) == 1
    assert _docker("ps", "-aq", "--filter", f"name={box}-gw") == ""
    assert _model_status(old_url, old_token) is None, "the old proxy still listens"

    _let_idle()
    boxes.say(session_id)

    assert not boxes.running(boxes.box(other))
    assert boxes.box(session_id) == box
    assert boxes.shell(session_id, "cat app/notes.txt").strip() == "draft"
    assert "app" in boxes.shell(session_id, "ls") and "?? notes.txt" in boxes.shell(
        session_id, "git -C app status --porcelain"
    )
    assert boxes.shell(session_id, "ls /tmp/scratch 2>/dev/null || echo none").strip() == "none"
    assert _isolation(boxes, session_id) == before
    [network] = before["box"]["Networks"]
    assert json.loads(_docker("network", "inspect", network))[0]["Internal"] is True
    new_url, new_token = _box_model(boxes, session_id)
    assert new_token != old_token
    assert _model_status(new_url, new_token) == 200
    assert _model_status(new_url, old_token) in (401, 403)


@pytest.mark.parametrize("boxes", [(1, "egress")], indirect=True, ids=["egress"])
def test_a_woken_box_still_reaches_the_internet_but_no_private_address(boxes: _Boxes) -> None:
    bridge = _docker("network", "inspect", "bridge", "-f", "{{(index .IPAM.Config 0).Gateway}}")
    # Both answer this machine, so only the proxy's own rule can keep a box from them.
    private, metadata = f"{bridge}:{boxes.stack.port}", "169.254.169.254:80"
    for address in (private, metadata):
        with httpx.Client(trust_env=False, timeout=10) as here:
            here.get(f"http://{address}/")

    def reached() -> dict[str, str]:
        targets = {"internet": "example.com:443", "private": private, "metadata": metadata}
        return {name: _through_proxy(boxes, first, target) for name, target in targets.items()}

    allowed = {"internet": "200", "private": "403", "metadata": "403"}
    first = boxes.session()
    assert reached() == allowed
    _let_idle()
    boxes.session()
    assert not boxes.running(boxes.box(first))
    _let_idle()
    boxes.say(first)
    assert reached() == allowed


@_slots(1)
def test_a_short_timer_survives_a_launch_at_the_limit(boxes: _Boxes) -> None:
    model = f"mock-{uuid.uuid4().hex[:8]}"
    session_id = boxes.session(model=model, timers=True)
    call = {
        "call_id": "call_timer",
        "name": "sys_timer_set",
        "arguments": json.dumps({"seconds": 75, "note": "check the build"}),
    }
    configure_mock_llm(boxes.mock, [{"tool_calls": [call]}, {"text": "Timer set."}], key=model)
    boxes.say(session_id, "Set the timer.")
    set_at = time.monotonic()
    started = boxes.inspect(boxes.box(session_id))["State"]["StartedAt"]
    _let_idle()

    boxes.refused()

    assert time.monotonic() - set_at < 70, "the timer fired before the launch was refused"
    boxes.until(lambda: "fired]" in json.dumps(boxes.items(session_id)), "the timer to fire")
    state = boxes.inspect(boxes.box(session_id))["State"]
    assert (state["Status"], state["StartedAt"]) == ("running", started)


@_slots(1)
def test_a_long_command_survives_a_launch_at_the_limit(boxes: _Boxes) -> None:
    session_id = boxes.session()
    with ThreadPoolExecutor(1) as pool:
        command = pool.submit(boxes.shell, session_id, "sleep 60; echo finished", 120)
        _let_idle()
        boxes.refused()
        assert not command.done()
        assert command.result().strip() == "finished"
    # Then it is idle like any other.
    _let_idle()
    boxes.session()
    assert not boxes.running(boxes.box(session_id))


@_slots(1)
def test_a_job_left_running_is_paused_only_after_the_longer_time(boxes: _Boxes) -> None:
    session_id = boxes.session()
    jobs = "cat /proc/[0-9]*/comm 2>/dev/null | grep -cx sleep || true"
    boxes.shell(session_id, "nohup setsid sleep 900 > job.log 2>&1 < /dev/null &")
    assert boxes.shell(session_id, jobs).strip() == "1", "the job ended with its command"
    _let_idle()
    boxes.refused()
    assert boxes.shell(session_id, jobs).strip() == "1"

    time.sleep(_MIN_IDLE_WITH_PROGRAMS_S + 5)
    boxes.session()
    assert not boxes.running(boxes.box(session_id))
    assert boxes.notices(session_id) == 1


@_slots(1)
def test_an_agent_the_agent_detached_counts_as_left_running(boxes: _Boxes) -> None:
    session_id = boxes.session()
    # A stand-in with an agent CLI's name: it only sleeps, and calls no model.
    boxes.shell(
        session_id,
        "printf '#!/usr/bin/env python3\\nimport time\\ntime.sleep(900)\\n' > claude && "
        "chmod +x claude && (nohup ./claude -p job > job.log 2>&1 < /dev/null &)",
    )
    find = """
import psutil
[job] = [p for p in psutil.process_iter() if p.cmdline()[1:] == ["./claude", "-p", "job"]]
assert not job.children()
print(job.ppid(), *job.parent().cmdline())
"""
    parent = boxes.shell(session_id, f"/opt/venv/bin/python -c {shlex.quote(find)}").split()
    assert parent[0] != "1" and "host" in parent, parent
    _let_idle()
    boxes.refused()
    assert boxes.running(boxes.box(session_id))


@_slots(1)
def test_a_sub_agent_survives_a_launch_at_the_limit(boxes: _Boxes) -> None:
    parent, child = (f"mock-{uuid.uuid4().hex[:8]}" for _ in range(2))
    helper = {
        "type": "agent",
        "description": "A helper.",
        "executor": {"harness": "openai-agents", "model": child},
        "prompt": "You help.",
    }
    session_id = boxes.session(model=parent, tools={"helper": helper})
    call = {
        "call_id": "call_send",
        "name": "sys_session_send",
        "arguments": json.dumps({"agent": "helper", "title": "work", "args": "Work slowly."}),
    }
    configure_mock_llm(boxes.mock, [{"tool_calls": [call]}, {"text": "Sent."}], key=parent)
    configure_mock_llm(boxes.mock, [{"text": "Helper finished.", "block": True}], key=child)
    assert boxes.post(session_id, "Ask the helper.").status_code < 300

    def working() -> bool:
        return bool(httpx.get(f"{boxes.mock}/gate/pending", trust_env=False).json()["pending"])

    boxes.until(working, "the helper to start")
    _let_idle()

    boxes.refused()

    assert working() and boxes.running(boxes.box(session_id))
    children = boxes.client.get(f"/v1/sessions/{session_id}/child_sessions").json()["data"]
    [helper_id] = [child["id"] for child in children]
    before = boxes.replies(session_id)
    release_mock_gate(boxes.mock)
    boxes.until(
        lambda: (
            boxes.replies(session_id) > before
            and "Helper finished." in json.dumps(boxes.items(helper_id))
        ),
        "the helper to finish and its parent to be told",
    )


@_slots(2)
def test_two_launches_at_once_take_two_slots(boxes: _Boxes) -> None:
    idle = [boxes.session(), boxes.session()]
    _let_idle()
    with ThreadPoolExecutor(2) as pool:
        new = list(pool.map(lambda _: boxes.session(), range(2)))
    assert [boxes.running(boxes.box(s)) for s in idle] == [False, False]
    assert [boxes.running(boxes.box(s)) for s in new] == [True, True]
    assert [boxes.notices(s) for s in (*idle, *new)] == [1, 1, 0, 0]


@_slots(2)
def test_a_message_sent_while_its_box_stops_is_answered(boxes: _Boxes) -> None:
    first = boxes.session()
    boxes.shell(first, "echo draft > notes.txt")
    second = boxes.session()
    _let_idle()
    with ThreadPoolExecutor(1) as pool:
        with boxes.held(_BEFORE_STOP):
            third = boxes.create()
            boxes.until(lambda: boxes.reached(_BEFORE_STOP), "the stop to begin")
            message = pool.submit(boxes.say, first)
            time.sleep(3)  # custom-lint: disable=sleep-then-assert -- proves the message waits
            assert not message.done() and boxes.replies(first) == 1
        message.result()
    assert boxes.shell(first, "cat notes.txt").strip() == "draft"
    # Waking it took the slot of the other idle one.
    assert not boxes.running(boxes.box(second))
    boxes.say(third)


@_slots(1)
def test_a_server_that_dies_mid_stop_wakes_the_box_afterwards(boxes: _Boxes) -> None:
    session_id = boxes.session()
    boxes.shell(session_id, "echo draft > notes.txt")
    box = boxes.box(session_id)
    _let_idle()
    with boxes.held(_MID_STOP):
        boxes.create()
        boxes.until(lambda: boxes.reached(_MID_STOP), "the box to stop")
        assert boxes.stack.server is not None
        boxes.stack.server.kill()
        boxes.stack.server.wait()
    assert not boxes.running(box) and boxes.running(f"{box}-gw")
    boxes.stack.start_server()
    boxes.say(session_id)
    assert boxes.box(session_id) == box
    assert boxes.shell(session_id, "cat notes.txt").strip() == "draft"


@pytest.mark.skipif(
    os.environ.get("DOCKER_BOX_E2E_RESTART_DAEMON") != "1", reason="restarts the Docker daemon"
)
@_slots(1)
def test_a_docker_restart_keeps_the_files(boxes: _Boxes) -> None:
    session_id = boxes.session()
    boxes.shell(session_id, "echo draft > notes.txt")
    box = boxes.box(session_id)
    subprocess.run(["sudo", "systemctl", "restart", "docker"], check=True)
    boxes.until(lambda: not boxes.running(box), "the box to be seen stopped")
    launcher = _launcher(boxes.inspect(box)["Config"]["Labels"]["neutral.zof.ai/instance"])
    launcher.sweep_orphans(now=time.time() + 3_600)
    boxes.say(session_id)
    assert boxes.box(session_id) == box
    assert boxes.shell(session_id, "cat notes.txt").strip() == "draft"


@_slots(1)
def test_archiving_frees_the_slot_and_unarchiving_brings_the_files_back(boxes: _Boxes) -> None:
    session_id = boxes.session()
    boxes.shell(session_id, "echo draft > notes.txt")
    box = boxes.box(session_id)
    url = f"/v1/sessions/{session_id}"
    boxes.client.patch(url, json={"archived": True}).raise_for_status()
    boxes.until(lambda: not boxes.running(box), "the archived session's box to stop")
    other = boxes.session()
    boxes.client.patch(f"/v1/sessions/{other}", json={"archived": True}).raise_for_status()
    boxes.until(lambda: not boxes.running(boxes.box(other)), "the other box to stop")
    boxes.client.patch(url, json={"archived": False}).raise_for_status()
    boxes.say(session_id)
    assert boxes.box(session_id) == box
    assert boxes.shell(session_id, "cat notes.txt").strip() == "draft"
    assert boxes.notices(session_id) == 0


def _docker_check(config: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "zof_neutral.cli", "sandbox", "docker-check"],
        env={**os.environ, "ZOF_NEUTRAL_CONFIG": str(config)},
        capture_output=True,
        text=True,
        timeout=300,
    )


@_slots(2)
def test_docker_check_leaves_running_boxes_alone(boxes: _Boxes, tmp_path: Path) -> None:
    session_id = boxes.session()
    box = boxes.box(session_id)
    before = boxes.inspect(box)["State"]
    gateway = boxes.inspect(f"{box}-gw")["State"]
    config = tmp_path / "server.yaml"

    checked = _docker_check(config)
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert "no direct route out" in checked.stdout

    # A second server process with the same instance runs its upkeep.
    instance = boxes.inspect(box)["Config"]["Labels"]["neutral.zof.ai/instance"]
    _launcher(instance).run_maintenance()

    other = boxes.session()
    full = _docker_check(config)
    assert full.returncode == 1, full.stdout
    assert "every sandbox place on this Docker host is in use" in full.stdout

    assert boxes.inspect(box)["State"] == before
    assert boxes.inspect(f"{box}-gw")["State"] == gateway
    assert _docker("ps", "-aq", "--filter", "name=zof-neutral-probe-") == ""
    boxes.say(session_id)
    assert boxes.running(boxes.box(other))
    assert [boxes.notices(s) for s in (session_id, other)] == [0, 0]


# ── the launcher alone, for failures a healthy server never causes ──────


def _launcher(instance: str, **kwargs: Any) -> DockerSandboxLauncher:
    kwargs.setdefault("engine", HttpDockerEngine())
    return DockerSandboxLauncher(
        **{"image": _IMAGE, "runtime": "runsc", "cpus": 1, "memory_mb": 1024, **kwargs},
        instance=instance,
    )


def _start(launcher: DockerSandboxLauncher, box: str) -> None:
    launcher.start_host(
        box,
        token="fake-launch-token",
        host_id="host_e2e",
        host_name="e2e",
        server_url="http://host.docker.internal:18000",
    )


@pytest.fixture
def instance() -> Iterator[str]:
    name = f"e2e-{uuid.uuid4().hex[:8]}"
    yield name
    _remove_all(name)


@pytest.fixture
def no_shell_image(tmp_path: Path) -> Iterator[str]:
    """Runs a gateway but not a host: Docker creates its container, then can't start it."""
    if shutil.which("docker") is None:
        pytest.skip("needs the docker CLI")
    tag = "neutral-box-e2e-no-shell:test"
    (tmp_path / "Dockerfile").write_text("FROM python:3.12-alpine\n")
    _docker("build", "-q", "-t", tag, str(tmp_path))
    yield tag
    _docker("rmi", "-f", tag)


def test_a_failed_wake_frees_the_slot_and_keeps_the_files(
    instance: str, no_shell_image: str
) -> None:
    launcher = _launcher(instance, max_concurrent=1)
    box = launcher.provision("e2e")
    _start(launcher, box)
    launcher.stop(box)
    launcher.resume(box)
    with pytest.raises(DockerSandboxError):
        _start(_launcher(instance, max_concurrent=1, image=no_shell_image), box)
    assert _docker("ps", "-aq", "--filter", f"name={box}") == ""
    assert _docker("volume", "inspect", f"{box}-home", f"{box}-state")
    other = launcher.provision("e2e")
    _start(launcher, other)
    launcher.terminate(other)
    launcher.resume(box)
    _start(launcher, box)
    assert launcher.is_running(box) is True


def test_a_box_from_before_pausing_existed_is_paused_and_woken(instance: str) -> None:
    launcher = _launcher(instance, max_concurrent=1)
    box = launcher.provision("e2e")
    _start(launcher, box)
    _docker("exec", box, "sh", "-c", "echo draft > /sandbox/notes.txt")
    # An older server left no marker that the box's files are kept.
    _docker("volume", "rm", "-f", f"{box}-kept")

    upgraded = _launcher(instance, max_concurrent=1)
    assert upgraded.sweep_orphans() == [] and upgraded.is_running(box) is True
    upgraded.stop(box)
    assert upgraded.sweep_orphans(now=time.time() + 3_600) == []
    upgraded.resume(box)
    _start(upgraded, box)
    assert _docker("exec", box, "cat", "/sandbox/notes.txt") == "draft"


class _DiesBeforeStart(HttpDockerEngine):
    """A server that is killed between creating a box's container and starting it."""

    def start_container(self, name: str) -> None:
        if not name.endswith("-gw"):
            raise KeyboardInterrupt
        super().start_container(name)


def test_a_crash_between_create_and_start_is_recovered(
    instance: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    launcher = _launcher(instance, max_concurrent=1)
    box = launcher.provision("e2e")
    _start(launcher, box)
    launcher.stop(box)
    with pytest.raises(KeyboardInterrupt):
        _start(_launcher(instance, max_concurrent=1, engine=_DiesBeforeStart()), box)
    assert _docker("inspect", "-f", "{{.State.Status}}", box) == "created"
    other = launcher.provision("e2e")
    with pytest.raises(DockerSandboxError):
        _start(launcher, other)
    monkeypatch.setattr(docker_sbx, "_CREATED_GRACE_S", 0.0)
    time.sleep(2)
    _start(launcher, other)
    assert launcher.sweep_orphans(now=time.time() + 3_600) == []
    assert _docker("ps", "-aq", "--filter", f"name={box}") == ""
    assert _docker("volume", "inspect", f"{box}-home", f"{box}-state")


def test_expiry_removes_everything(instance: str) -> None:
    launcher = _launcher(instance, max_lifetime_s=45)
    paused, running = launcher.provision("e2e"), launcher.provision("e2e")
    for box in (paused, running):
        _start(launcher, box)
    launcher.stop(paused)
    assert launcher.sweep_orphans() == []
    deadline = time.monotonic() + 60
    removed: set[str] = set()
    while removed != {paused, running} and time.monotonic() < deadline:
        time.sleep(3)
        removed |= set(launcher.sweep_orphans())
    assert removed == {paused, running}
    for kind in (["ps", "-aq"], ["volume", "ls", "-q"]):
        assert _docker(*kind, "--filter", f"label=neutral.zof.ai/instance={instance}") == ""
    for box in (paused, running):
        with pytest.raises(AssertionError):
            _docker("network", "inspect", f"{box}-net")
