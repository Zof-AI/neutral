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
ignores the setting. Laptops are unchanged.
"""

from __future__ import annotations

import logging
import os
import pwd
import shutil
from dataclasses import dataclass
from pathlib import Path

from zof_neutral._platform import IS_POSIX

logger = logging.getLogger(__name__)

SESSION_USER_ENV_VAR = "ZOF_NEUTRAL_SESSION_USER"
"""Account that shells run as when the runner is root, e.g. ``"zof-session"``."""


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


def configured_session_user() -> SessionUser | None:
    """The account shells must run as, or ``None`` to keep the runner's own.

    Read at each launch so a change applies to the next shell without a restart.

    :returns: The session user when the runner is root and
        ``ZOF_NEUTRAL_SESSION_USER`` names an account; ``None`` when the setting
        is empty or the runner is not root.
    :raises SessionUserError: When the setting names no account or names root.
        The shell must fail to start rather than run as root.
    """
    name = os.environ.get(SESSION_USER_ENV_VAR, "").strip()
    if not name or not IS_POSIX or os.geteuid() != 0:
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
