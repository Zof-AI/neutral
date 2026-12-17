"""Run user shells as an unprivileged session user when the runner is root.

A host that runs as root (a hosted container, for example) would otherwise give
every editor who opens a shell tab a root shell: one that can read the runner's
private homes, provider keys and bridge files. Setting
``ZOF_NEUTRAL_SESSION_USER`` to an unprivileged account makes the runner start
those shells' tmux servers as that account instead.

The runner never acts as a tmux client of a server the session user owns while
it still holds root: such a server can tell its clients to run commands. Every
tmux client for a socket in a directory owned by another user therefore drops to
that directory's owner first (:func:`tmux_client_argv`). The drop is
``setpriv``: the root parent sets the uid, gid and an empty group list, then sets
``no_new_privs`` so a setuid program inside the shell can't regain root.

A runner that is not root can't switch users and is already unprivileged, so it
ignores the setting. Laptops are unchanged. A root runner with the setting unset
starts no shell at all; ``root`` allows root shells on purpose.
"""

from __future__ import annotations

import logging
import os
import shutil
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from zof_neutral.util.platform import IS_POSIX

if IS_POSIX:
    import pwd  # Windows has no pwd, and host code imports this module there.

logger = logging.getLogger(__name__)

SESSION_USER_ENV_VAR = "ZOF_NEUTRAL_SESSION_USER"
"""Account that shells run as when the runner is root, e.g. ``"zof-session"``."""

SESSION_WORKSPACE = "/workspace"
"""The host image's folder that the runner and its session user can both write."""


class SessionUserError(RuntimeError):
    """The configured session user can't be used, so the shell must not start."""


@dataclass(frozen=True)
class SessionUser:
    """An unprivileged account that shells run as.

    :param name: Account name, e.g. ``"zof-session"``.
    :param uid: Its user id, e.g. ``1000670000``.
    :param gid: Its primary group id, e.g. ``1000670000``.
    :param home: Its home directory, e.g. ``"/home/zof-session"``.
    """

    name: str
    uid: int
    gid: int
    home: str

    def environment(self) -> dict[str, str]:
        """The identity variables a shell running as this user expects.

        :returns: e.g. ``{"HOME": "/home/zof-session", "USER": "zof-session",
            "LOGNAME": "zof-session"}``.
        """
        return {"HOME": self.home, "USER": self.name, "LOGNAME": self.name}


ROOT_OPT_OUT = "root"
"""Setting value that lets a root runner start shells as root on purpose."""

# Executables that make a terminal an interactive shell even when a caller
# marks it as an agent CLI. Basenames, compared after unwrapping ``env``.
_SHELL_EXECUTABLES = frozenset(
    {"bash", "zsh", "fish", "sh", "dash", "ksh", "mksh", "tcsh", "csh", "nu", "pwsh", "busybox"}
)

_warned_root_opt_out = False


def configured_session_user() -> SessionUser | None:
    """The account shells must run as, or ``None`` to keep the runner's own.

    Read at each launch so a change applies to the next shell without a restart.
    Fails closed: a root runner without a usable account starts no shell.

    :returns: The session user when the runner is root and
        ``ZOF_NEUTRAL_SESSION_USER`` names an account; ``None`` when the runner
        is not root, or when the setting is ``root`` (a deliberate opt-out).
    :raises SessionUserError: When the runner is root and the setting is
        unset, names no account, or names an account with uid or gid 0.
    """
    global _warned_root_opt_out
    if not IS_POSIX or os.geteuid() != 0:
        return None
    name = os.environ.get(SESSION_USER_ENV_VAR, "").strip()
    if not name:
        raise SessionUserError(
            f"The runner is root and {SESSION_USER_ENV_VAR} is unset, so shells would run "
            f"as root. Set it to an unprivileged account (the host image has "
            f"zof-session), or to {ROOT_OPT_OUT!r} to allow root shells on purpose"
        )
    if name == ROOT_OPT_OUT:
        if not _warned_root_opt_out:
            _warned_root_opt_out = True
            logger.warning(
                "%s=%s: shells and user commands run as root; anyone with edit access "
                "to a session can read this host's keys and bridge files",
                SESSION_USER_ENV_VAR,
                ROOT_OPT_OUT,
            )
        return None
    try:
        entry = pwd.getpwnam(name)
    except KeyError:
        raise SessionUserError(
            f"{SESSION_USER_ENV_VAR} names {name!r}, which is not an account on this host"
        ) from None
    if entry.pw_uid == 0 or entry.pw_gid == 0:
        raise SessionUserError(f"{SESSION_USER_ENV_VAR} must name an unprivileged account")
    return SessionUser(name=name, uid=entry.pw_uid, gid=entry.pw_gid, home=entry.pw_dir)


def user_commands_run_as_runner() -> bool:
    """Whether a user command may run as the runner's own user right now.

    For routes that run a command without a terminal, which can't drop.

    :returns: ``True`` when the runner is not root or the setting is ``root``;
        ``False`` when commands must run as a session user or can't run at all.
    """
    try:
        return configured_session_user() is None
    except SessionUserError:
        return False


def _can_write_folder(user: SessionUser, folder: str) -> bool:
    try:
        info = os.stat(folder)
    except OSError:
        return False
    if not stat.S_ISDIR(info.st_mode):
        return False
    if info.st_uid == user.uid:
        needed = stat.S_IWUSR | stat.S_IXUSR
    elif info.st_gid == user.gid:
        needed = stat.S_IWGRP | stat.S_IXGRP
    else:
        needed = stat.S_IWOTH | stat.S_IXOTH
    return info.st_mode & needed == needed


def expand_user_path(path: str) -> str:
    """Expand ``~`` in a path a person chose to the folder they can work in.

    On a root host with a session user the runner's home holds keys and that user
    can't write there, so ``~`` is :data:`SESSION_WORKSPACE` when the user can write it.

    :param path: e.g. ``"~/app"`` or ``"/srv/app"``.
    :returns: e.g. ``"/workspace/app"`` on such a host, ``"/Users/alice/app"`` on a laptop.
    """
    if path == "~" or path.startswith("~/"):
        try:
            user = configured_session_user()
        except SessionUserError:
            user = None
        if user is not None and _can_write_folder(user, SESSION_WORKSPACE):
            return SESSION_WORKSPACE + path[1:]
    return os.path.expanduser(path)


def command_executable(command: str, args: Sequence[str]) -> str:
    """The program a terminal command runs, looking through ``env``.

    :param command: The terminal's command, e.g. ``"env"``.
    :param args: Its arguments, e.g. ``["-u", "TOKEN", "A=1", "bash", "-l"]``.
    :returns: The executable's basename, e.g. ``"bash"``; ``"env"`` when
        ``env`` runs nothing.
    """
    if os.path.basename(command) != "env":
        return os.path.basename(command)
    words = iter(args)
    for word in words:
        if word == "--":
            return os.path.basename(next(words, "env"))
        if word in ("-S", "--split-string"):
            split = next(words, "").split()
            return os.path.basename(split[0]) if split else "env"
        if word in ("-u", "--unset", "-C", "--chdir"):
            next(words, None)
            continue
        if word.startswith("-") or "=" in word:
            continue
        return os.path.basename(word)
    return "env"


def session_user_for_terminal(
    command: str | None, args: Sequence[str], *, agent_cli: bool
) -> SessionUser | None:
    """Who a new terminal runs as: the one decision every terminal launch makes.

    Every terminal is a shell for this purpose unless runner code launched it
    as a native agent CLI (Codex, Claude, the Zof Neutral TUI and others),
    which keeps the runner's user until agents get their own. A command that is
    an interactive shell is a shell even then.

    :param command: The terminal's command, e.g. ``"bash"`` or ``"codex"``;
        ``None`` runs the login shell.
    :param args: Its arguments, e.g. ``["-l"]``.
    :param agent_cli: Runner code built this command to run an agent CLI. A
        command that came from a request or a declared terminal is never one.
    :returns: The account to run as, or ``None`` for the runner's own user.
    :raises SessionUserError: When the terminal must not start (see
        :func:`configured_session_user`).
    """
    if agent_cli and command and command_executable(command, args) not in _SHELL_EXECUTABLES:
        return None
    return configured_session_user()


def privilege_drop_argv(uid: int, gid: int, *, keep_env: bool) -> list[str]:
    """Argv prefix that runs the rest of the command as *uid*/*gid*.

    :param uid: Target user id, e.g. ``1000670000``.
    :param gid: Target group id, e.g. ``1000670000``.
    :param keep_env: Keep the caller's environment. ``False`` resets it to the
        target user's login basics (keeping ``TERM``), so the runner's own
        variables never sit in a process the session user can read.
    :returns: e.g. ``["/usr/bin/setpriv", "--reuid=1000670000", ..., "--"]``.
    :raises SessionUserError: When ``setpriv`` is not installed.
    """
    setpriv = shutil.which("setpriv")
    if setpriv is None:
        raise SessionUserError("setpriv (util-linux) is required to drop to the session user")
    argv = [setpriv, f"--reuid={uid}", f"--regid={gid}", "--clear-groups", "--no-new-privs"]
    if not keep_env:
        argv.append("--reset-env")
    argv.append("--")
    return argv


def socket_owner(socket_path: str | os.PathLike[str]) -> tuple[int, int] | None:
    """The non-root owner of a tmux socket's directory, when the runner is root.

    :param socket_path: tmux socket, e.g. ``"/tmp/zof-neutral-terminal-x/tmux/tmux.sock"``.
    :returns: ``(uid, gid)`` of the directory when the runner is root and the
        directory belongs to another account; otherwise ``None``.
    """
    if not IS_POSIX or os.geteuid() != 0:
        return None
    try:
        info = os.stat(Path(socket_path).parent)
    except OSError:
        return None
    if info.st_uid == 0:
        return None
    return info.st_uid, info.st_gid


def tmux_client_argv(
    tmux: str, socket_path: str | os.PathLike[str], *, keep_env: bool = False
) -> list[str]:
    """Argv for a tmux client of *socket_path*, dropped to the server's owner.

    :param tmux: tmux executable, e.g. ``"/usr/bin/tmux"``.
    :param socket_path: tmux socket, e.g. ``"/tmp/zof-neutral-terminal-x/tmux.sock"``.
    :param keep_env: Keep the caller's environment after a drop, for the client
        that starts the server with the pane's environment.
    :returns: e.g. ``["/usr/bin/tmux", "-S", "/tmp/.../tmux.sock"]``, with a
        ``setpriv`` prefix when the socket belongs to a session user.
    :raises SessionUserError: When a drop is needed and ``setpriv`` is missing.
    """
    owner = socket_owner(socket_path)
    prefix = [] if owner is None else privilege_drop_argv(*owner, keep_env=keep_env)
    return [*prefix, tmux, "-S", str(socket_path)]
