"""An orphan sweep may act only on owner identities it can resolve."""

from __future__ import annotations

import errno
import os
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import pytest

import zof_neutral.inner.terminal as terminal_mod
from zof_neutral.native import owner_claim


@pytest.mark.parametrize("failure", ["spawn", "timeout", "nonzero"])
def test_failed_reap_preserves_control_socket_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    directory = tmp_path / "zof-neutral-terminal-retry"
    directory.mkdir()
    socket = directory / "tmux.sock"
    socket.touch()
    owner_claim.write_owner_claim(directory)
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)

    def fail(*args: object, **kwargs: object) -> SimpleNamespace:
        if failure == "spawn":
            raise OSError(errno.EAGAIN, "cannot fork")
        if failure == "timeout":
            raise subprocess.TimeoutExpired("tmux", 10)
        return SimpleNamespace(returncode=1, stderr=b"permission denied")

    monkeypatch.setattr(terminal_mod.subprocess, "run", fail)
    assert terminal_mod.reap_orphaned_terminals() == 0
    assert socket.exists()
    monkeypatch.setattr(
        terminal_mod.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0)
    )
    assert terminal_mod.reap_orphaned_terminals() == 1
    assert not directory.exists()


def test_reap_removes_stale_socket_when_tmux_reports_server_gone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "zof-neutral-terminal-stale"
    directory.mkdir()
    socket = directory / "tmux.sock"
    socket.touch()
    owner_claim.write_owner_claim(directory)
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)

    monkeypatch.setattr(
        terminal_mod.subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stderr=f"no server running on {socket}".encode()
        ),
    )

    assert terminal_mod.reap_orphaned_terminals() == 1
    assert not directory.exists()


@pytest.mark.parametrize(
    "record",
    [
        b"123456789",
        b"123456789\npid_ns=foreign\nboot=local-boot\n",
        b"123456789\npid_ns=local-ns\nboot=other-boot\n",
        b"\xff",
    ],
)
def test_sweep_preserves_unresolvable_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, record: bytes
) -> None:
    directory = tmp_path / "zof-neutral-terminal-owned"
    directory.mkdir()
    (directory / "owner.pid").write_bytes(record)
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)
    monkeypatch.setattr(owner_claim, "current_pid_namespace", lambda: "local-ns")
    monkeypatch.setattr(owner_claim, "current_boot_id", lambda: "local-boot")

    assert terminal_mod.reap_orphaned_terminals() == 0
    assert directory.exists()


@pytest.fixture
def short_tmp() -> Iterator[Path]:
    """A short folder: pytest's own tmp path can pass the 108-byte Unix socket limit."""
    path = Path(tempfile.mkdtemp(prefix="zn-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux is not installed")
@pytest.mark.parametrize("ownership", ["legacy", "foreign", "dead_local"])
def test_sweep_only_kills_real_tmux_with_proven_dead_owner(
    short_tmp: Path, monkeypatch: pytest.MonkeyPatch, ownership: str
) -> None:
    """A live server survives even when its owner's PID is not locally visible."""
    tmp_path = short_tmp
    directory = tmp_path / "zof-neutral-terminal-live"
    directory.mkdir()
    record = "123456789\n"
    if ownership != "legacy":
        namespace = "local-ns" if ownership == "dead_local" else "foreign"
        record += f"pid_ns={namespace}\nboot=local-boot\n"
    (directory / "owner.pid").write_text(record)
    base = ["tmux", "-S", str(directory / "tmux.sock"), "-f", os.devnull]
    subprocess.run(
        [*base, "new-session", "-d", "-s", "main", "sleep 60"],
        check=True,
        capture_output=True,
        timeout=10,
    )
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_process_alive", lambda pid: False)
    monkeypatch.setattr(owner_claim, "current_pid_namespace", lambda: "local-ns")
    monkeypatch.setattr(owner_claim, "current_boot_id", lambda: "local-boot")
    try:
        assert terminal_mod.reap_orphaned_terminals() == (1 if ownership == "dead_local" else 0)
        result = subprocess.run(
            [*base, "has-session", "-t", "main"],
            check=False,
            capture_output=True,
            timeout=10,
        )
        assert (result.returncode == 0) is (ownership != "dead_local")
    finally:
        subprocess.run([*base, "kill-server"], check=False, capture_output=True, timeout=10)


def test_hard_exit_kills_only_this_process_terminals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A runner about to hard-exit kills its own tmux servers and leaves others alone."""
    mine = tmp_path / "zof-neutral-terminal-mine"
    mine.mkdir()
    (mine / "tmux.sock").touch()
    owner_claim.write_owner_claim(mine)
    other = tmp_path / "zof-neutral-terminal-other"
    other.mkdir()
    (other / "tmux.sock").touch()
    namespace = owner_claim.current_pid_namespace() or ""
    (other / owner_claim.OWNER_PID_FILENAME).write_text(f"{os.getpid() + 1}\npid_ns={namespace}\n")
    monkeypatch.setattr(terminal_mod, "_terminals_tmp_root", lambda: tmp_path)
    monkeypatch.setattr(terminal_mod, "_tmux_available", lambda: True)
    killed: list[str] = []

    def run(argv: list[str], **kwargs: object) -> SimpleNamespace:
        killed.append(" ".join(argv))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(terminal_mod.subprocess, "run", run)

    assert terminal_mod.kill_terminals_owned_by_this_process() == 1
    assert len(killed) == 1 and str(mine) in killed[0] and "kill-server" in killed[0]
    assert not mine.exists()
    assert other.exists()
