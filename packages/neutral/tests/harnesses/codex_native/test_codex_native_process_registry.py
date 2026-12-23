"""Tests for crash-safe native Codex process registry reconciliation."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import select
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Generator
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests._helpers.polling import poll_until
from zof_neutral.harnesses.codex_native import app_server
from zof_neutral.harnesses.codex_native import process_registry as registry

fcntl = pytest.importorskip("fcntl")
_REAL_PROCESS_START_IDENTITY = registry._process_start_identity
_REAL_PROCESS_GROUP_MATCHES_ENTRY = registry._process_group_matches_entry
_REAL_PROCESS_GROUP_EXISTS = registry._process_group_exists
_REAL_PID_ALIVE = registry._pid_alive


@pytest.fixture(autouse=True)
def _fake_processes_have_no_kernel_identity(monkeypatch) -> None:
    """Keep synthetic PID fixtures independent of processes on the test host."""
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: None)
    monkeypatch.setattr(registry, "_process_group_matches_entry", lambda _entry: True)
    monkeypatch.setattr(registry, "_process_group_exists", lambda _pgid: False)
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: False)


def _registry_payload(path: Path) -> list[dict[str, object]]:
    """
    Return the raw JSON registry payload.

    :param path: Registry file path.
    :returns: Parsed registry entries.
    """
    return json.loads(path.read_text(encoding="utf-8"))


def _assert_forgotten_once_gone(path: Path, monkeypatch) -> None:
    """The record stays while the process may still run, as nothing else proves whose it is."""
    assert _registry_payload(path) != []
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: None)
    registry.reconcile_codex_native_process_registry(registry_path=path)
    assert _registry_payload(path) == []


def test_registry_add_remove_round_trip(tmp_path: Path) -> None:
    """Registry writes and removes a tagged codex child entry."""
    path = tmp_path / "registry.json"

    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        tmux_session_name="zof-neutral-codex-123",
        session_tag="tag-123",
        owner_lock_path=tmp_path / "owner.lock",
        registry_path=path,
    )

    assert _registry_payload(path) == [
        {
            "pid": 123,
            "pgid": 456,
            "tmux_session_name": "zof-neutral-codex-123",
            "session_tag": "tag-123",
            "owner_lock_path": str(tmp_path / "owner.lock"),
        }
    ]

    registry.unregister_codex_native_process("tag-123", registry_path=path)

    assert _registry_payload(path) == []


def test_reconciliation_reaps_alive_tagged_process(tmp_path: Path, monkeypatch) -> None:
    """A live process with the matching cmdline tag is reaped by process group."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda _pid: "codex zof_neutral_crash_teardown_tag=tag-123 app-server",
    )
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == [(456, signal.SIGTERM)]
    _assert_forgotten_once_gone(path, monkeypatch)


def test_reconciliation_skips_pid_reuse_without_matching_tag(tmp_path: Path, monkeypatch) -> None:
    """A reused PID is never killed when the cmdline lacks the session tag."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(registry, "_process_cmdline", lambda _pid: "python unrelated.py")
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == []


def test_reconciliation_uses_process_start_identity_after_argv0_is_lost(
    tmp_path: Path, monkeypatch
) -> None:
    """A matching process birth identity survives the Codex npm shim."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_process_cmdline", lambda _pid: "codex app-server")
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == [(456, signal.SIGTERM)]
    _assert_forgotten_once_gone(path, monkeypatch)


def test_reconciliation_skips_reused_pid_with_different_process_start_identity(
    tmp_path: Path, monkeypatch
) -> None:
    """A recycled PID cannot make reconciliation kill the replacement process."""
    path = tmp_path / "registry.json"
    identities = iter(("linux:boot:123", "linux:boot:456"))
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: next(identities))
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == []


def test_reconciliation_retains_alive_process_when_identity_is_unreadable(
    tmp_path: Path, monkeypatch
) -> None:
    """A transient identity read failure must not discard a live child."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: None)
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: True)
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path)[0]["process_start_identity"] == "linux:boot:123"


def test_reconciliation_retains_process_when_pgid_changed(tmp_path: Path, monkeypatch) -> None:
    """A matching PID is not signaled through a stale process-group id."""
    path = tmp_path / "registry.json"
    monkeypatch.setattr(registry, "_process_start_identity", lambda _pid: "linux:boot:123")
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    monkeypatch.setattr(registry, "_process_group_matches_entry", lambda _entry: False)
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path)[0]["pgid"] == 456


def test_reconciliation_reaps_real_process_after_argv0_marker_is_lost(
    tmp_path: Path, monkeypatch
) -> None:
    """Kernel identity reaps a live process whose command line has no tag."""
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)
    monkeypatch.setattr(
        registry,
        "_process_group_matches_entry",
        _REAL_PROCESS_GROUP_MATCHES_ENTRY,
    )
    path = tmp_path / "registry.json"
    sleeper = "import time; time.sleep(300)"
    wrapper = (
        "import os,sys,time; time.sleep(0.2); "
        f"os.execv(sys.executable, [sys.executable, '-c', {sleeper!r}, 'app-server'])"
    )
    victim = subprocess.Popen(
        ["python zof_neutral_crash_teardown_tag=lost-after-exec", "-c", wrapper],
        executable=sys.executable,
        start_new_session=True,
    )
    try:
        registry.register_codex_native_process(
            pid=victim.pid,
            pgid=os.getpgid(victim.pid),
            session_tag="marker-lost-by-shim",
            owner_lock_path=None,
            registry_path=path,
        )
        deadline = time.monotonic() + 5.0
        while "zof_neutral_crash_teardown_tag" in registry._process_cmdline(victim.pid):
            assert time.monotonic() < deadline, "wrapper did not exec the marker-free process"
            time.sleep(0.01)

        registry.reconcile_codex_native_process_registry(registry_path=path)

        victim.wait(timeout=5.0)
        registry.reconcile_codex_native_process_registry(registry_path=path)
        assert _registry_payload(path) == []
    finally:
        with contextlib.suppress(ProcessLookupError):
            victim.kill()
        with contextlib.suppress(Exception):
            victim.wait(timeout=5.0)


_MODEL_PROBE_LAUNCHER = """
import asyncio, json, os, sys
from pathlib import Path

from zof_neutral.harnesses.codex_native import app_server


async def main() -> None:
    codex_path, listen_url, probe_home = sys.argv[1:4]
    discovery = await app_server._start_codex_model_discovery_process(
        codex_path=codex_path,
        listen_url=listen_url,
        env=app_server._clean_codex_env() | {"CODEX_HOME": probe_home},
        cwd=Path(probe_home),
    )
    pid = discovery.process.pid
    print(json.dumps({"pid": pid, "pgid": os.getpgid(pid)}), flush=True)
    await asyncio.sleep(300)


asyncio.run(main())"""


def _process_has_exited(pid: int) -> bool:
    """Return whether *pid* is gone or a zombie nobody has reaped yet."""
    try:
        stat = (Path("/proc") / str(pid) / "stat").read_text(encoding="utf-8")
        state = stat.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        return False
    return state in {"Z", "X"}


def _fake_codex(tmp_path: Path) -> str:
    """Write a stand-in ``codex`` that stays alive whatever arguments it gets."""
    codex = tmp_path / "codex"
    codex.write_text("#!/bin/sh\nexec sleep 300\n", encoding="utf-8")
    codex.chmod(0o755)
    return str(codex)


def _read_probe_identity(launcher: subprocess.Popen[str], *, timeout: float) -> dict[str, int]:
    assert launcher.stdout is not None
    ready, _, _ = select.select([launcher.stdout], [], [], timeout)
    line = launcher.stdout.readline() if ready else ""
    if not line:
        launcher.kill()
        _, stderr = launcher.communicate(timeout=5.0)
        pytest.fail(f"launcher never reported its model probe: {stderr.strip()}")
    return json.loads(line)


def test_reconciliation_reaps_crash_leftover_model_probe_app_server(
    tmp_path: Path, monkeypatch
) -> None:
    """A fresh Host reaps the model-probe app-server a crashed Host left behind."""
    monkeypatch.setenv("ZOF_NEUTRAL_CODEX_NATIVE_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)
    monkeypatch.setattr(
        registry, "_process_group_matches_entry", _REAL_PROCESS_GROUP_MATCHES_ENTRY
    )
    registry_path = registry.codex_native_process_registry_path()
    probe_home = tmp_path / "codex-model-probe"
    probe_home.mkdir()
    repo_root = Path(app_server.__file__).resolve().parents[3]
    launcher_env = {**os.environ, "PYTHONPATH": str(repo_root)}

    # Killing the separate launcher releases the probe's owner lock like a real
    # Host crash; this test process then plays the fresh Host.
    launcher = subprocess.Popen(
        [
            sys.executable,
            "-c",
            _MODEL_PROBE_LAUNCHER,
            _fake_codex(tmp_path),
            f"ws://127.0.0.1:{app_server._allocate_loopback_port()}",
            str(probe_home),
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=launcher_env,
    )
    probe_pgid: int | None = None
    try:
        probe = _read_probe_identity(launcher, timeout=30.0)
        probe_pid, probe_pgid = probe["pid"], probe["pgid"]
        assert not _process_has_exited(probe_pid), "probe exited before the Host could crash"
        recorded = [(entry.pid, entry.pgid) for entry in registry._read_registry(registry_path)]
        assert recorded == [(probe_pid, probe_pgid)], (
            "the discovery spawn did not record the probe in the crash-safe registry"
        )

        launcher.kill()
        launcher.wait(timeout=5.0)
        assert not _process_has_exited(probe_pid), "probe did not outlive the crashed Host"

        registry.reconcile_codex_native_process_registry()

        poll_until(lambda: _process_has_exited(probe_pid), timeout_s=10.0, interval_s=0.05)
        poll_until(
            lambda: (
                registry.reconcile_codex_native_process_registry()
                or registry._read_registry(registry_path) == []
            ),
            timeout_s=10.0,
            interval_s=0.05,
        )
    finally:
        with contextlib.suppress(ProcessLookupError):
            launcher.kill()
        with contextlib.suppress(Exception):
            launcher.wait(timeout=5.0)
        if probe_pgid is not None and probe_pgid != os.getpgrp():
            with contextlib.suppress(ProcessLookupError):
                os.killpg(probe_pgid, signal.SIGKILL)


def test_model_probe_stop_unregisters_and_releases_its_lock(tmp_path: Path, monkeypatch) -> None:
    """Stopping a probe normally removes its registry entry and owner lock."""
    monkeypatch.setenv("ZOF_NEUTRAL_CODEX_NATIVE_STATE_DIR", str(tmp_path / "state"))
    registry_path = registry.codex_native_process_registry_path()

    async def _probe_lifecycle() -> None:
        discovery = await app_server._start_codex_model_discovery_process(
            codex_path=_fake_codex(tmp_path),
            listen_url=f"ws://127.0.0.1:{app_server._allocate_loopback_port()}",
            env=app_server._clean_codex_env(),
            cwd=tmp_path,
        )
        try:
            entries = registry._read_registry(registry_path)
            assert [entry.pid for entry in entries] == [discovery.process.pid]
            owner_lock_path = entries[0].owner_lock_path
            assert owner_lock_path is not None
            assert registry._owner_lock_held(owner_lock_path)
        finally:
            await app_server._stop_codex_model_discovery_process(discovery)
        assert registry._read_registry(registry_path) == []
        assert not Path(owner_lock_path).exists()

    asyncio.run(_probe_lifecycle())


def test_reconciliation_skips_live_sibling_when_owner_lock_is_held(
    tmp_path: Path, monkeypatch
) -> None:
    """A healthy sibling child is not reaped while its launcher owns the lock."""
    path = tmp_path / "registry.json"
    owner_lock = tmp_path / "owner.lock"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=owner_lock,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_owner_lock_held", lambda value: value == str(owner_lock))
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda _pid: "codex zof_neutral_crash_teardown_tag=tag-123 app-server",
    )
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == [
        {
            "pid": 123,
            "pgid": 456,
            "tmux_session_name": None,
            "session_tag": "tag-123",
            "owner_lock_path": str(owner_lock),
        }
    ]


def test_reconciliation_reaps_when_owner_lock_is_not_held(tmp_path: Path, monkeypatch) -> None:
    """A tagged child is reaped after its owning launcher lock is gone."""
    path = tmp_path / "registry.json"
    owner_lock = tmp_path / "owner.lock"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=owner_lock,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_owner_lock_held", lambda _value: False)
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid == 123)
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda _pid: "codex zof_neutral_crash_teardown_tag=tag-123 app-server",
    )
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == [(456, signal.SIGTERM)]
    _assert_forgotten_once_gone(path, monkeypatch)


def test_reconciliation_drops_dead_pids(tmp_path: Path, monkeypatch) -> None:
    """Dead process entries are discarded without kill attempts."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        session_tag="tag-123",
        owner_lock_path=None,
        registry_path=path,
    )
    killed: list[tuple[int, signal.Signals]] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda _pid: False)
    monkeypatch.setattr(registry.os, "killpg", lambda pgid, sig: killed.append((pgid, sig)))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed == []
    assert _registry_payload(path) == []


def test_tmux_session_reaped_only_when_recorded_name_exists(tmp_path: Path, monkeypatch) -> None:
    """Matching tagged process reaps only the recorded existing tmux session."""
    path = tmp_path / "registry.json"
    registry.register_codex_native_process(
        pid=123,
        pgid=456,
        tmux_session_name="zof-neutral-codex-live",
        session_tag="tag-live",
        owner_lock_path=None,
        registry_path=path,
    )
    registry.register_codex_native_process(
        pid=124,
        pgid=457,
        tmux_session_name="zof-neutral-codex-missing",
        session_tag="tag-missing",
        owner_lock_path=None,
        registry_path=path,
    )
    killed_tmux: list[str] = []
    monkeypatch.setattr(registry, "_pid_alive", lambda pid: pid in {123, 124})
    monkeypatch.setattr(
        registry,
        "_process_cmdline",
        lambda pid: (
            "codex "
            f"zof_neutral_crash_teardown_tag=tag-{'live' if pid == 123 else 'missing'} "
            "app-server"
        ),
    )
    monkeypatch.setattr(registry.os, "killpg", lambda _pgid, _sig: None)
    monkeypatch.setattr(
        registry,
        "_tmux_session_exists",
        lambda name: name == "zof-neutral-codex-live",
    )
    monkeypatch.setattr(registry, "_kill_tmux_session", lambda name: killed_tmux.append(name))

    registry.reconcile_codex_native_process_registry(registry_path=path)

    assert killed_tmux == ["zof-neutral-codex-live"]
    _assert_forgotten_once_gone(path, monkeypatch)


def test_owner_lock_liveness_round_trip(tmp_path: Path, monkeypatch) -> None:
    """A held owner lock reads as held; releasing it makes the entry reapable."""
    monkeypatch.setattr(registry, "_codex_native_state_root", lambda: tmp_path)
    lock = registry.acquire_codex_native_process_owner_lock()
    assert lock is not None
    assert registry._owner_lock_held(str(lock.path)) is True
    lock.close()
    assert registry._owner_lock_held(str(lock.path)) is False


def test_registry_lock_serializes_read_modify_write(tmp_path: Path) -> None:
    """The registry lock is exclusive across the read-modify-write window."""
    path = tmp_path / "registry.json"
    with registry._registry_lock(path):
        fd = registry.os.open(str(path) + ".lock", registry.os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            registry.os.close(fd)


_WRAPPED_SERVERS: list[tuple[int, str | None]] = []


@pytest.fixture
def _real_processes(tmp_path: Path, monkeypatch) -> Generator[Callable[..., subprocess.Popen]]:
    """Start real processes, and use the real identity checks on them."""
    monkeypatch.setattr(registry, "_process_start_identity", _REAL_PROCESS_START_IDENTITY)
    monkeypatch.setattr(
        registry, "_process_group_matches_entry", _REAL_PROCESS_GROUP_MATCHES_ENTRY
    )
    monkeypatch.setattr(registry, "_process_group_exists", _REAL_PROCESS_GROUP_EXISTS)
    monkeypatch.setattr(registry, "_pid_alive", _REAL_PID_ALIVE)
    monkeypatch.setattr(registry, "_codex_native_state_root", lambda: tmp_path)
    started: list[subprocess.Popen] = []

    def start(*args: str, code: str = "", record: bool = False) -> subprocess.Popen:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"{code}\nprint(flush=True)\nimport time; time.sleep(300)",
                *args,
            ],
            stdout=subprocess.PIPE,
            start_new_session=True,
        )
        started.append(proc)
        assert proc.stdout is not None
        proc.stdout.readline()
        if record:
            registry.register_codex_native_process(
                pid=proc.pid, pgid=proc.pid, session_tag=f"tag-{proc.pid}", owner_lock_path=None
            )
        return proc

    yield start
    for pid, identity in _WRAPPED_SERVERS:
        if _REAL_PROCESS_START_IDENTITY(pid) == identity:
            os.kill(pid, signal.SIGKILL)
    _WRAPPED_SERVERS.clear()
    for proc in started:
        # Its own handle, as the id of one that ended may be someone else's by now.
        proc.kill()
        proc.communicate(timeout=5.0)


_IGNORES_SIGTERM = "import signal; signal.signal(signal.SIGTERM, signal.SIG_IGN)"


@pytest.mark.parametrize("code", ["", _IGNORES_SIGTERM], ids=["ends", "ignores-sigterm"])
def test_reap_state_dir_stops_only_what_neutral_started(
    tmp_path: Path, _real_processes, code: str
) -> None:
    """A person's own process stays, even when its command reads like the app-server's."""
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    ours = _real_processes(str(state_dir), "app-server", code=code, record=True)
    other_session = _real_processes(str(tmp_path / "other"), "app-server", record=True)
    theirs = _real_processes(str(state_dir), "app-server")

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.5) == 1

    ours.wait(timeout=5.0)
    assert theirs.poll() is None
    assert other_session.poll() is None


def test_reap_state_dir_spares_a_process_that_reused_a_recorded_pid(
    tmp_path: Path, monkeypatch, _real_processes
) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    with monkeypatch.context() as patched:
        patched.setattr(registry, "_process_start_identity", lambda _pid: "earlier")
        theirs = _real_processes(str(state_dir), "app-server", record=True)

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.1) == 0
    assert theirs.poll() is None


def test_reap_state_dir_needs_a_recorded_start_time(
    tmp_path: Path, monkeypatch, _real_processes
) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    with monkeypatch.context() as patched:
        patched.setattr(registry, "_process_start_identity", lambda _pid: None)
        unknown = _real_processes(str(state_dir), "app-server", record=True)

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.1) == 0
    assert unknown.poll() is None


def test_reap_state_dir_stops_the_app_server_behind_a_recorded_wrapper(
    tmp_path: Path, _real_processes
) -> None:
    """The recorded process may be a wrapper that ends before the server it started."""
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    wrapper, server = _start_wrapped_server(state_dir, _real_processes)

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.5) == 2

    wrapper.wait(timeout=5.0)
    poll_until(lambda: _process_has_exited(server), timeout_s=5.0, interval_s=0.05)


def test_reap_state_dir_still_ends_a_process_that_reconciliation_could_not(
    tmp_path: Path, _real_processes
) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    ours = _real_processes(str(state_dir), "app-server", code=_IGNORES_SIGTERM, record=True)
    registry.reconcile_codex_native_process_registry()
    assert ours.poll() is None

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.1) == 1

    ours.wait(timeout=5.0)
    registry.reconcile_codex_native_process_registry()
    assert _records() == []


@pytest.fixture
def _ps_only(tmp_path: Path, monkeypatch) -> None:
    """Read start times from ``ps``, as on macOS."""
    monkeypatch.setattr(registry, "_PROC_ROOT", tmp_path / "no-proc")


@pytest.mark.usefixtures("_ps_only")
def test_reap_state_dir_does_not_depend_on_language_or_time_zone(
    tmp_path: Path, monkeypatch, _real_processes
) -> None:
    """A record written by a service is read by a shell with other settings."""
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    with monkeypatch.context() as patched:
        patched.setenv("LC_ALL", "de_DE.UTF-8")
        patched.setenv("TZ", "Asia/Tokyo")
        ours = _real_processes(str(state_dir), "app-server", record=True)

    monkeypatch.setenv("LC_ALL", "C")
    monkeypatch.setenv("TZ", "America/New_York")
    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.5) == 1
    ours.wait(timeout=5.0)


def _record_as_before(pid: int, started_at: str) -> None:
    path = registry.codex_native_process_registry_path()
    entry = registry.CodexNativeProcessEntry(
        pid=pid,
        pgid=pid,
        tmux_session_name=None,
        session_tag="old",
        process_start_identity=f"ps:{started_at}",
    )
    registry._write_registry(path, [entry])


def _records() -> list[registry.CodexNativeProcessEntry]:
    return registry._read_registry(registry.codex_native_process_registry_path())


@pytest.mark.usefixtures("_ps_only")
def test_a_record_from_an_older_version_still_matches(tmp_path: Path, _real_processes) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    ours = _real_processes(str(state_dir), "app-server")
    command = ["ps", "-p", str(ours.pid), "-ww", "-o", "lstart="]
    _record_as_before(ours.pid, subprocess.check_output(command, text=True).strip())

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.5) == 1
    ours.wait(timeout=5.0)


@pytest.mark.usefixtures("_ps_only")
def test_an_older_record_in_another_time_zone_is_kept_and_stops_nothing(
    tmp_path: Path, monkeypatch, _real_processes
) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    maybe_ours = _real_processes(str(state_dir), "app-server")
    monkeypatch.setenv("TZ", "Asia/Tokyo")
    command = ["ps", "-p", str(maybe_ours.pid), "-ww", "-o", "lstart="]
    _record_as_before(maybe_ours.pid, subprocess.check_output(command, text=True).strip())
    monkeypatch.setenv("TZ", "UTC")

    registry.reconcile_codex_native_process_registry()
    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.1) == 0

    assert maybe_ours.poll() is None
    assert len(_records()) == 1


@pytest.mark.usefixtures("_ps_only")
def test_an_older_record_of_a_process_with_other_seconds_is_dropped(
    tmp_path: Path, _real_processes
) -> None:
    theirs = _real_processes("app-server")
    command = ["ps", "-p", str(theirs.pid), "-ww", "-o", "lstart="]
    clock = subprocess.check_output(command, text=True).split()[3]
    seconds = (int(clock[-2:]) + 30) % 60
    _record_as_before(theirs.pid, f"Wed Dec 23 {clock[:-2]}{seconds:02d} 2026")

    registry.reconcile_codex_native_process_registry()

    assert theirs.poll() is None
    assert _records() == []


def _start_wrapped_server(state_dir: Path, start: Callable[..., subprocess.Popen]):
    """Start a wrapper that has started an app-server; returns it and the server's id."""
    server = f"{_IGNORES_SIGTERM}; print(flush=True); import time; time.sleep(300)"
    code = (
        f"import subprocess, sys\nchild = subprocess.Popen([sys.executable, '-c', {server!r}, "
        f"{str(state_dir)!r}, 'app-server'], stdout=subprocess.PIPE)\nchild.stdout.readline()"
    )
    wrapper = start("wrapper", code=code, record=True)
    matches = registry._live_codex_app_server_processes(state_dir) or {}
    (pid,) = matches.keys() - {wrapper.pid}
    _WRAPPED_SERVERS.append((pid, registry._process_start_identity(pid)))
    return wrapper, pid


def test_reap_state_dir_stops_a_server_whose_wrapper_was_killed(
    tmp_path: Path, _real_processes
) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    wrapper, server = _start_wrapped_server(state_dir, _real_processes)
    registry.record_codex_native_process_members(f"tag-{wrapper.pid}")
    wrapper.kill()
    wrapper.wait(timeout=5.0)

    # Closing the session keeps what still runs, and so does the next start.
    registry.unregister_codex_native_process(f"tag-{wrapper.pid}")
    registry.reconcile_codex_native_process_registry()
    assert len(_records()) == 1
    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.3) == 1

    poll_until(lambda: _process_has_exited(server), timeout_s=5.0, interval_s=0.05)
    registry.reconcile_codex_native_process_registry()
    assert _records() == []


def test_a_group_that_no_recorded_process_is_in_is_spared_but_remembered(
    tmp_path: Path, _real_processes
) -> None:
    """The same group number alone doesn't show who started what is in it."""
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    wrapper, server = _start_wrapped_server(state_dir, _real_processes)
    wrapper.kill()
    wrapper.wait(timeout=5.0)

    registry.reconcile_codex_native_process_registry()

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.1) == 0
    assert not _process_has_exited(server)
    assert len(_records()) == 1


def test_a_reused_member_id_does_not_show_whose_group_it_is(
    tmp_path: Path, _real_processes
) -> None:
    state_dir = tmp_path / "deadbeefdeadbeefdeadbeefdeadbeef"
    wrapper, server = _start_wrapped_server(state_dir, _real_processes)
    registry.record_codex_native_process_members(f"tag-{wrapper.pid}")
    path = registry.codex_native_process_registry_path()
    payload = _registry_payload(path)
    kind = payload[0]["members"][0][1].split(":")[0]
    payload[0]["members"] = [[server, f"{kind}:earlier"]]
    path.write_text(json.dumps(payload), encoding="utf-8")
    wrapper.kill()
    wrapper.wait(timeout=5.0)

    registry.reconcile_codex_native_process_registry()

    assert registry.reap_codex_native_processes_for_state_dir(state_dir, grace_s=0.1) == 0
    assert not _process_has_exited(server)


@pytest.mark.parametrize("content", [b"\xff\xfe[", b"[{", b"{}"], ids=["bytes", "json", "shape"])
def test_a_damaged_registry_is_set_aside_and_reported_once(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    path = tmp_path / "registry.json"
    path.write_bytes(content)

    registry.reconcile_codex_native_process_registry(registry_path=path)
    registry.register_codex_native_process(
        pid=123, pgid=456, session_tag="tag", owner_lock_path=None, registry_path=path
    )

    assert len(_registry_payload(path)) == 1
    assert (tmp_path / "registry.damaged.json").read_bytes() == content
    assert len([record for record in caplog.records if "damaged" in record.message]) == 1


def test_a_started_app_server_records_what_its_wrapper_started(
    tmp_path: Path, monkeypatch
) -> None:
    recorded: list[str] = []
    monkeypatch.setattr(app_server, "record_codex_native_process_members", recorded.append)

    class _Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None: ...

        async def connect(self) -> None: ...

    monkeypatch.setattr(app_server, "CodexAppServerClient", _Client)

    async def _ready() -> None:
        server = object.__new__(app_server.CodexNativeAppServer)
        server.proc = server.listen_url = server.stderr_task = server.recent_stderr = None
        server.socket_path = tmp_path / "s"
        server.process_registry_tag = "tag"
        server.process_owner_lock = SimpleNamespace()
        await server._wait_until_ready()
        await server.record_members_task

    asyncio.run(_ready())
    assert recorded == ["tag"]


def test_reap_state_dir_without_matches_is_a_noop(tmp_path: Path) -> None:
    """A state dir no live process references reaps nothing."""
    assert registry.reap_codex_native_processes_for_state_dir(tmp_path / "no-match") == 0


def test_liveness_probe_maps_listing_outcomes(monkeypatch, tmp_path: Path) -> None:
    """The state-dir liveness probe reads matches as alive and an unknown listing as alive."""
    state_dir = tmp_path / "state"
    monkeypatch.setattr(registry, "_live_codex_app_server_processes", lambda _d: {123: 456})
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is True
    monkeypatch.setattr(registry, "_live_codex_app_server_processes", lambda _d: {})
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is False
    monkeypatch.setattr(registry, "_live_codex_app_server_processes", lambda _d: None)
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is True


def test_live_app_server_listing_matches_only_state_dir_app_servers(
    monkeypatch, tmp_path: Path
) -> None:
    """Only foreign live app-servers naming the state dir count as lease owners."""
    state_dir = tmp_path / "codex-native" / "abc123"
    own_pgid = os.getpgid(0)
    listing = "\n".join(
        [
            f"111 222 codex app-server --listen ws://127.0.0.1:1 -c foo={state_dir}",
            "333 444 codex app-server --listen ws://127.0.0.1:2 -c foo=/other/dir",
            f"555 666 sqlite3 {state_dir}/state_5.sqlite",
            f"{os.getpid()} 777 codex app-server {state_dir}",
            f"888 {own_pgid} codex app-server {state_dir}",
            "malformed",
        ]
    )
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=listing),
    )

    assert registry._live_codex_app_server_processes(state_dir) == {111: 222}


def test_live_app_server_listing_matches_json_escaped_state_dir(
    monkeypatch, tmp_path: Path
) -> None:
    """A live owner whose state dir reaches argv JSON-escaped is still matched."""
    state_dir = tmp_path / "jos\u00e9" / "codex-native" / "abc123"
    escaped = json.dumps(str(state_dir))[1:-1]
    assert escaped != str(state_dir)
    listing = (
        "111 222 codex -c mcp_servers.zof-neutral.args="
        f'["-m", "bridge", "--bridge-dir", "{escaped}"] app-server --listen ws://127.0.0.1:1'
    )
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=0, stdout=listing),
    )

    assert registry._live_codex_app_server_processes(state_dir) == {111: 222}
    assert registry.codex_native_process_alive_for_state_dir(state_dir) is True


def test_live_app_server_listing_unavailable_reads_unknown(monkeypatch, tmp_path: Path) -> None:
    """A failed process listing reads as unknown (None), never as empty."""

    def _raise(*_args, **_kwargs):
        raise OSError("no ps")

    monkeypatch.setattr(registry.subprocess, "run", _raise)

    assert registry._live_codex_app_server_processes(tmp_path) is None

    # A nonzero ``ps`` exit with empty stdout is also unknown, not "no owner".
    monkeypatch.setattr(
        registry.subprocess,
        "run",
        lambda *_a, **_k: SimpleNamespace(returncode=1, stdout=""),
    )

    assert registry._live_codex_app_server_processes(tmp_path) is None
    assert registry.codex_native_process_alive_for_state_dir(tmp_path) is True
