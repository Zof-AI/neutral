"""A root runner starts user shells, and talks to their tmux, as the session user."""

from __future__ import annotations

import asyncio
import os
import pwd
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from zof_neutral.inner import session_user as session_user_mod
from zof_neutral.inner import terminal as terminal_mod
from zof_neutral.inner.datamodel import OSEnvSpec, TerminalEnvSpec
from zof_neutral.inner.session_user import (
    SESSION_USER_ENV_VAR,
    SessionUser,
    SessionUserError,
    configured_session_user,
    tmux_client_argv,
)
from zof_neutral.terminals import registry as registry_mod
from zof_neutral.terminals.file_staging import StagingRefused

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX accounts only")

_USER = SessionUser(name="zof-session", uid=4242, gid=4343, home="/home/zof-session")
_SETPRIV = "/usr/bin/setpriv"
_DROP = [_SETPRIV, "--reuid=4242", "--regid=4343", "--clear-groups", "--no-new-privs"]


def _passwd(name: str, uid: int, gid: int) -> pwd.struct_passwd:
    return pwd.struct_passwd((name, "x", uid, gid, "", f"/home/{name}", "/bin/bash"))


@pytest.fixture
def as_root(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(session_user_mod.os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        session_user_mod.shutil, "which", lambda name, path=None: f"/usr/bin/{name}"
    )


def _own_socket_dirs_by(
    monkeypatch: pytest.MonkeyPatch, owner: dict[Path, tuple[int, int]]
) -> None:
    """Report *owner* for these socket directories and root for any other path."""
    real_stat = os.stat

    def fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
        found = owner.get(Path(path))
        if found is None:
            return real_stat(path, *args, **kwargs)
        return SimpleNamespace(st_uid=found[0], st_gid=found[1])

    monkeypatch.setattr(session_user_mod.os, "stat", fake_stat)


def test_unset_or_unprivileged_runner_keeps_its_own_user(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(SESSION_USER_ENV_VAR, raising=False)
    monkeypatch.setattr(session_user_mod.os, "geteuid", lambda: 0)
    assert configured_session_user() is None

    # A runner that is not root can't switch and is already unprivileged.
    monkeypatch.setenv(SESSION_USER_ENV_VAR, "zof-session")
    monkeypatch.setattr(session_user_mod.os, "geteuid", lambda: 1000)
    assert configured_session_user() is None


def test_root_runner_resolves_the_named_account(
    monkeypatch: pytest.MonkeyPatch, as_root: None
) -> None:
    monkeypatch.setenv(SESSION_USER_ENV_VAR, " zof-session ")
    monkeypatch.setattr(
        session_user_mod.pwd, "getpwnam", lambda name: _passwd(name, _USER.uid, _USER.gid)
    )
    assert configured_session_user() == _USER


@pytest.mark.parametrize(
    ("uid", "gid", "missing"),
    [(0, 4343, False), (4242, 0, False), (4242, 4343, True)],
    ids=["root-uid", "root-gid", "unknown-account"],
)
def test_root_runner_refuses_an_account_it_cannot_safely_use(
    monkeypatch: pytest.MonkeyPatch, as_root: None, uid: int, gid: int, missing: bool
) -> None:
    def getpwnam(name: str) -> pwd.struct_passwd:
        if missing:
            raise KeyError(name)
        return _passwd(name, uid, gid)

    monkeypatch.setenv(SESSION_USER_ENV_VAR, "zof-session")
    monkeypatch.setattr(session_user_mod.pwd, "getpwnam", getpwnam)
    with pytest.raises(SessionUserError):
        configured_session_user()


def test_tmux_client_drops_to_the_owner_of_the_socket_dir(
    monkeypatch: pytest.MonkeyPatch, as_root: None, tmp_path: Path
) -> None:
    socket_dir = tmp_path / "tmux"
    _own_socket_dirs_by(monkeypatch, {socket_dir: (_USER.uid, _USER.gid)})
    socket = socket_dir / "tmux.sock"

    assert tmux_client_argv("/usr/bin/tmux", socket) == [
        *_DROP,
        "--reset-env",
        "--",
        "/usr/bin/tmux",
        "-S",
        str(socket),
    ]
    assert tmux_client_argv("/usr/bin/tmux", socket, keep_env=True)[: len(_DROP) + 1] == [
        *_DROP,
        "--",
    ]


def test_tmux_client_of_a_runner_owned_socket_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, as_root: None, tmp_path: Path
) -> None:
    _own_socket_dirs_by(monkeypatch, {tmp_path: (0, 0)})
    socket = tmp_path / "tmux.sock"
    assert tmux_client_argv("tmux", socket) == ["tmux", "-S", str(socket)]

    # Not root: never a drop, whoever owns the directory.
    _own_socket_dirs_by(monkeypatch, {tmp_path: (_USER.uid, _USER.gid)})
    monkeypatch.setattr(session_user_mod.os, "geteuid", lambda: 1000)
    assert tmux_client_argv("tmux", socket) == ["tmux", "-S", str(socket)]


def test_tmux_client_fails_closed_without_setpriv(
    monkeypatch: pytest.MonkeyPatch, as_root: None, tmp_path: Path
) -> None:
    _own_socket_dirs_by(monkeypatch, {tmp_path: (_USER.uid, _USER.gid)})
    monkeypatch.setattr(session_user_mod.shutil, "which", lambda _name: None)
    with pytest.raises(SessionUserError):
        tmux_client_argv("tmux", tmp_path / "tmux.sock")


def _create_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> tuple[terminal_mod.TerminalInstance, list[tuple[str, int, int]]]:
    chowned: list[tuple[str, int, int]] = []
    monkeypatch.setattr(
        terminal_mod.os, "chown", lambda path, uid, gid: chowned.append((str(path), uid, gid))
    )
    monkeypatch.setattr(terminal_mod, "_require_supported_tmux", lambda: None)
    created = terminal_mod.create_terminal_instance(
        "bash",
        "s1",
        TerminalEnvSpec(os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path))),
        session_user=_USER,
    )
    return created.instance, chowned


def test_session_user_terminal_gets_its_own_socket_dir_inside_a_runner_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    instance, chowned = _create_instance(monkeypatch, tmp_path)
    try:
        private_dir = instance.private_dir
        socket_dir = private_dir / "tmux"
        assert instance.socket_path == socket_dir / "tmux.sock"
        assert instance.session_user == _USER
        # The session user may only traverse the runner's dir, and owns only its socket dir.
        assert stat.S_IMODE(private_dir.stat().st_mode) == 0o711
        assert stat.S_IMODE(socket_dir.stat().st_mode) == 0o700
        assert chowned == [(str(socket_dir), _USER.uid, _USER.gid)]
        assert instance._clipboard_bridge is not None
        assert instance._clipboard_bridge.pane_owner == (_USER.uid, _USER.gid)
        # Unsandboxed staging lands in the runner's data dir, which the pane can't read.
        with pytest.raises(StagingRefused):
            instance.staging_area()
        # The orphan sweep finds the moved socket.
        assert instance.socket_path in terminal_mod._instance_socket_paths(private_dir)
    finally:
        asyncio.run(instance.close())


def test_session_user_launch_runs_tmux_and_the_pane_as_that_user(
    monkeypatch: pytest.MonkeyPatch, as_root: None, tmp_path: Path
) -> None:
    instance, _ = _create_instance(monkeypatch, tmp_path)
    instance._clipboard_bridge = None
    _own_socket_dirs_by(monkeypatch, {instance.socket_path.parent: (_USER.uid, _USER.gid)})
    monkeypatch.setenv("HOME", "/root")
    calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

    class _Done:
        returncode = 0

        async def communicate(self) -> tuple[bytes, bytes]:
            return b"", b""

    async def fake_exec(*argv: str, **kwargs: Any) -> _Done:
        calls.append((argv, kwargs))
        return _Done()

    monkeypatch.setattr(terminal_mod.asyncio, "create_subprocess_exec", fake_exec)
    try:
        asyncio.run(instance.launch(cwd=tmp_path))
        asyncio.run(instance._tmux("display-message", "-p", "x"))
    finally:
        instance.running = False
        asyncio.run(instance.close())

    (launch_argv, launch_kwargs), (probe_argv, _) = calls[0], calls[1]
    # The server, and so the pane, starts as the session user with the pane's env.
    assert list(launch_argv[: len(_DROP) + 1]) == [*_DROP, "--"]
    assert "new-session" in launch_argv
    pane_env = launch_kwargs["env"]
    assert (pane_env["HOME"], pane_env["USER"], pane_env["LOGNAME"]) == (
        _USER.home,
        _USER.name,
        _USER.name,
    )
    # Later clients drop too, without carrying the runner's environment along.
    assert list(probe_argv[: len(_DROP) + 2]) == [*_DROP, "--reset-env", "--"]


def test_registry_runs_shells_as_the_session_user_but_not_framework_roles(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[SessionUser | None] = []

    class _Stop(Exception):
        pass

    def fake_create(*_args: object, session_user: SessionUser | None, **_kwargs: object) -> None:
        seen.append(session_user)
        raise _Stop

    monkeypatch.setattr(registry_mod, "configured_session_user", lambda: _USER)
    monkeypatch.setattr(registry_mod, "create_terminal_instance", fake_create)
    registry = registry_mod.TerminalRegistry()
    spec = TerminalEnvSpec(os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)))
    for run_as_session_user in (True, False):
        with pytest.raises(_Stop):
            asyncio.run(
                registry.launch(
                    "conv_x", "bash", "s1", spec, run_as_session_user=run_as_session_user
                )
            )
    assert seen == [_USER, None]
