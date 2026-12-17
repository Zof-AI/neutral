"""A root runner starts user shells, and talks to their tmux, as the session user."""

from __future__ import annotations

import asyncio
import os
import pwd
import stat
import time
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
    expand_user_path,
    session_user_for_terminal,
    tmux_client_argv,
    user_commands_run_as_runner,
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


def test_unprivileged_runner_keeps_its_own_user(monkeypatch: pytest.MonkeyPatch) -> None:
    # A runner that is not root (a laptop) can't switch and is already unprivileged.
    monkeypatch.setattr(session_user_mod.os, "geteuid", lambda: 1000)
    for value in (None, "zof-session"):
        if value is None:
            monkeypatch.delenv(SESSION_USER_ENV_VAR, raising=False)
        else:
            monkeypatch.setenv(SESSION_USER_ENV_VAR, value)
        assert configured_session_user() is None
        assert session_user_for_terminal("bash", [], agent_cli=False) is None
        assert user_commands_run_as_runner()


@pytest.mark.parametrize("value", [None, "", "  "], ids=["unset", "empty", "blank"])
def test_root_runner_with_the_setting_unset_refuses_every_shell(
    monkeypatch: pytest.MonkeyPatch, as_root: None, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(SESSION_USER_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(SESSION_USER_ENV_VAR, value)
    with pytest.raises(SessionUserError, match="unset"):
        configured_session_user()
    with pytest.raises(SessionUserError):
        session_user_for_terminal("bash", ["-l"], agent_cli=False)
    with pytest.raises(SessionUserError):
        session_user_for_terminal(None, [], agent_cli=True)
    assert not user_commands_run_as_runner()
    # Agent CLIs that runner code starts are not shells, so they still start.
    assert session_user_for_terminal("codex", ["--remote"], agent_cli=True) is None


def test_root_opt_out_runs_shells_as_root_on_purpose(
    monkeypatch: pytest.MonkeyPatch, as_root: None
) -> None:
    monkeypatch.setenv(SESSION_USER_ENV_VAR, "root")
    assert configured_session_user() is None
    assert session_user_for_terminal("bash", [], agent_cli=False) is None
    assert user_commands_run_as_runner()


@pytest.mark.parametrize(
    ("command", "args", "agent_cli", "drops"),
    [
        ("bash", [], False, True),
        # A request that carries the bridge-inject marker is still a user command.
        ("claude", [], False, True),
        ("codex", ["--remote", "ws://x"], True, False),
        ("/usr/local/bin/claude", [], True, False),
        ("env", ["-u", "TOKEN", "A=1", "claude", "--model", "x"], True, False),
        ("/venv/bin/python3", ["-m", "zof_neutral", "attach", "conv_x"], True, False),
        # An interactive shell is a shell even under a framework role.
        ("bash", [], True, True),
        ("/bin/zsh", ["-l"], True, True),
        ("env", ["-u", "TOKEN", "CLAUDE_X=1", "bash", "-l"], True, True),
        ("env", ["-i", "--", "sh", "-c", "claude"], True, True),
        ("env", ["-S", "bash -l"], True, True),
        (None, [], True, True),
    ],
)
def test_one_decision_drops_shells_and_user_commands_but_not_agent_clis(
    monkeypatch: pytest.MonkeyPatch,
    as_root: None,
    command: str | None,
    args: list[str],
    agent_cli: bool,
    drops: bool,
) -> None:
    monkeypatch.setenv(SESSION_USER_ENV_VAR, "zof-session")
    monkeypatch.setattr(
        session_user_mod.pwd, "getpwnam", lambda name: _passwd(name, _USER.uid, _USER.gid)
    )
    expected = _USER if drops else None
    assert session_user_for_terminal(command, args, agent_cli=agent_cli) == expected
    assert not user_commands_run_as_runner()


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
        terminal_mod.os,
        "chown",
        lambda path, uid, gid, **_kw: chowned.append((str(path), uid, gid)),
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


def test_registry_asks_the_one_decision_with_the_spec_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, as_root: None
) -> None:
    seen: list[SessionUser | None] = []

    class _Stop(Exception):
        pass

    def fake_create(*_args: object, session_user: SessionUser | None, **_kwargs: object) -> None:
        seen.append(session_user)
        raise _Stop

    monkeypatch.setenv(SESSION_USER_ENV_VAR, "zof-session")
    monkeypatch.setattr(
        session_user_mod.pwd, "getpwnam", lambda name: _passwd(name, _USER.uid, _USER.gid)
    )
    monkeypatch.setattr(registry_mod, "create_terminal_instance", fake_create)
    registry = registry_mod.TerminalRegistry()
    os_env = OSEnvSpec(type="caller_process", cwd=str(tmp_path))
    launches = [
        (TerminalEnvSpec(os_env=os_env, command="bash"), False),
        (TerminalEnvSpec(os_env=os_env, command="codex"), True),
        (TerminalEnvSpec(os_env=os_env, command="bash"), True),
    ]
    for spec, agent_cli in launches:
        with pytest.raises(_Stop):
            asyncio.run(registry.launch("conv_x", "t", "s1", spec, agent_cli=agent_cli))
    assert seen == [_USER, None, _USER]


def test_registry_refuses_a_shell_on_a_root_runner_with_the_setting_unset(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, as_root: None
) -> None:
    def fake_create(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("no terminal may be created")

    monkeypatch.delenv(SESSION_USER_ENV_VAR, raising=False)
    monkeypatch.setattr(registry_mod, "create_terminal_instance", fake_create)
    registry = registry_mod.TerminalRegistry()
    spec = TerminalEnvSpec(
        os_env=OSEnvSpec(type="caller_process", cwd=str(tmp_path)), command="bash"
    )
    with pytest.raises(SessionUserError):
        asyncio.run(registry.launch("conv_x", "bash", "s1", spec))


@pytest.fixture
def session_workspace(
    monkeypatch: pytest.MonkeyPatch, as_root: None, tmp_path: Path
) -> tuple[Path, Path]:
    """A root host with ``zof-session`` set: ``(workspace, runner home)``."""
    workspace, home = tmp_path / "workspace", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv(SESSION_USER_ENV_VAR, "zof-session")
    # The test's own group stands in for zof-session's; the uid never owns the folder.
    gid = workspace.stat().st_gid
    monkeypatch.setattr(
        session_user_mod.pwd, "getpwnam", lambda name: _passwd(name, _USER.uid, gid or 1)
    )
    monkeypatch.setattr(session_user_mod, "SESSION_WORKSPACE", str(workspace))
    return workspace, home


def test_home_is_the_shared_workspace_on_a_root_host(
    session_workspace: tuple[Path, Path],
) -> None:
    workspace, home = session_workspace
    workspace.chmod(0o2775)
    if workspace.stat().st_gid == 0:
        pytest.skip("needs a non-root group")
    assert expand_user_path("~") == str(workspace)
    assert expand_user_path("~/app") == f"{workspace}/app"
    # A path someone names in full is never moved.
    assert expand_user_path(str(home)) == str(home)


@pytest.mark.parametrize("mode", [0o755, 0o2765, None])
def test_home_stays_when_the_session_user_cannot_write_the_workspace(
    session_workspace: tuple[Path, Path], mode: int | None
) -> None:
    workspace, home = session_workspace
    if mode is None:
        workspace.rmdir()
    else:
        workspace.chmod(mode)
    assert expand_user_path("~/app") == f"{home}/app"


@pytest.mark.parametrize("setting", [None, "root"])
def test_home_stays_without_a_session_user(
    session_workspace: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, setting: str | None
) -> None:
    workspace, home = session_workspace
    workspace.chmod(0o777)
    if setting is None:
        monkeypatch.delenv(SESSION_USER_ENV_VAR)
    else:
        monkeypatch.setenv(SESSION_USER_ENV_VAR, setting)
    assert expand_user_path("~") == str(home)


def test_home_stays_when_the_runner_is_not_root(
    session_workspace: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    workspace, home = session_workspace
    workspace.chmod(0o777)
    monkeypatch.setattr(session_user_mod.os, "geteuid", lambda: 1000)
    assert expand_user_path("~") == str(home)


@pytest.fixture
def owned_by_session_user(monkeypatch: pytest.MonkeyPatch) -> list[tuple[int, int]]:
    """Every dir reads as the session user's; drops run as the test user and are recorded."""
    drops: list[tuple[int, int]] = []

    def drop(uid: int, gid: int, *, keep_env: bool) -> list[str]:
        assert not keep_env
        drops.append((uid, gid))
        return []

    def no_chown(*_args: object, **_kw: object) -> None:
        raise AssertionError("root must not take over the session user's dir")

    monkeypatch.setattr(terminal_mod, "socket_owner", lambda _path: (_USER.uid, _USER.gid))
    monkeypatch.setattr(terminal_mod, "privilege_drop_argv", drop)
    monkeypatch.setattr(terminal_mod.os, "chown", no_chown)
    return drops


def test_closed_terminal_leaves_no_dir(
    owned_by_session_user: list[tuple[int, int]], tmp_path: Path
) -> None:
    private_dir = tmp_path / "zof-neutral-terminal-x"
    (private_dir / "tmux" / "extra").mkdir(parents=True)
    (private_dir / "tmux" / "extra" / "file").write_text("x")
    terminal_mod._remove_private_dir(private_dir)
    assert not private_dir.exists()
    assert owned_by_session_user == [(_USER.uid, _USER.gid)]


def test_stopped_cleanup_does_not_hold_the_runner(
    owned_by_session_user: list[tuple[int, int]],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The session user can stop its own ``rm``, which root may not be allowed to kill."""
    monkeypatch.setattr(terminal_mod, "_REAP_KILL_TIMEOUT_S", 0.2)
    monkeypatch.setattr(
        terminal_mod, "privilege_drop_argv", lambda *_a, **_kw: ["sh", "-c", "sleep 5"]
    )

    def kill(*_args: object) -> None:
        raise PermissionError

    monkeypatch.setattr(terminal_mod.subprocess.Popen, "kill", kill)
    started = time.monotonic()
    terminal_mod._remove_owned_dir(tmp_path)
    assert time.monotonic() - started < 3


def test_undeletable_socket_dir_keeps_its_owner(
    owned_by_session_user: list[tuple[int, int]], tmp_path: Path
) -> None:
    """A dir the cleanup can't empty stays the session user's, so tmux clients still drop."""
    if os.geteuid() == 0:
        pytest.skip("root can empty any dir")
    private_dir = tmp_path / "zof-neutral-terminal-x"
    locked = private_dir / "tmux" / "locked"
    locked.mkdir(parents=True)
    (locked / "file").write_text("x")
    locked.chmod(0)
    try:
        terminal_mod._remove_private_dir(private_dir)
        assert locked.is_dir()
    finally:
        locked.chmod(0o700)


def test_unreadable_socket_dir_counts_as_present(tmp_path: Path) -> None:
    """Otherwise a root host's sweep of crashed terminals stops at the first such dir."""
    if os.geteuid() == 0:
        pytest.skip("root can read any dir")
    socket_dir = tmp_path / "tmux"
    socket_dir.mkdir()
    assert terminal_mod._may_exist(socket_dir / "tmux.sock") is False
    socket_dir.chmod(0)
    try:
        assert terminal_mod._may_exist(socket_dir / "tmux.sock") is True
    finally:
        socket_dir.chmod(0o700)
