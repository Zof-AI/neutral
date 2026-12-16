"""End typing into a terminal by hand, for a session that now takes input only from its room."""

from __future__ import annotations

import contextlib
import logging
import shlex
from typing import TYPE_CHECKING

from zof_neutral.inner.terminal import _TmuxTargetGoneError

if TYPE_CHECKING:
    from zof_neutral.inner.terminal import TerminalInstance

_logger = logging.getLogger(__name__)

TYPING_CLOSED = "Type in the room; the agent works in its copy."
_KEYS = "zof-typing-closed"
# Viewers stay: a read-only client, and the web bridge's read-only one, which drops input itself.
_VIEWER = (
    "#{||:#{client_readonly},#{&&:#{client_control_mode},#{m:*ignore-size*,#{client_flags}}}}"
)
_SWEEPS = 3


def typing_stopped(room: str) -> str:
    """The line someone typing is left with: why it stopped, and where to write instead."""
    return (
        "Typing here has stopped: other agents joined, so this terminal only follows the room. "
        f"Write in the room instead: zof-neutral attach {room}"
    )


def _leave_command(room: str) -> list[str]:
    # Double quotes, not single: the tmux command parser on older releases
    # (3.4) drops the detach when this is nested inside its own quoting.
    text = typing_stopped(room)
    for char in ("\\", '"', "$", "`"):
        text = text.replace(char, "\\" + char)
    return ["-E", f'printf "%s\\n" "{text}"']


async def _set_pane_input(instance: TerminalInstance, *, on: bool) -> bool:
    """Open or close every pane to all input, whoever sends it; whether each one changed."""
    panes = (await instance._tmux_output("list-panes", "-a", "-F", "#{pane_id}")).split()
    for pane in panes:
        await instance._tmux_output("select-pane", "-e" if on else "-d", "-t", pane)
    off = await instance._tmux_output("list-panes", "-a", "-F", "#{pane_input_off}")
    return set(off.split()) <= {"0" if on else "1"}


async def close_terminal_typing(instance: TerminalInstance, room: str) -> bool:
    """Stop all input to *instance* and disconnect who was typing; whether input is off.

    Input is off at the pane itself, so it doesn't matter who attaches, when, or how. Any key
    someone attached still presses makes them leave, with the reason.
    """
    detach = shlex.join(["detach-client", *_leave_command(room)])
    # "run-shell true", not "": older tmux releases refuse the empty command.
    leave = f'if-shell -F "#{{client_readonly}}" "run-shell true" {shlex.quote(detach)}'
    # Older tmux (3.4) never fires an "Any" binding in a custom key table, so someone
    # attaching after the close would stay. The hook turns them away as they arrive.
    named = shlex.join(["detach-client", "-t", "#{client_name}", *_leave_command(room)])
    arrived = (
        f'if-shell -F "#{{||:#{{client_readonly}},#{{client_control_mode}}}}"'
        f' "run-shell true" {shlex.quote(named)}'
    )
    try:
        await instance._tmux_output("bind-key", "-T", _KEYS, "Any", leave)
        await instance._tmux_output("set-option", "-g", "key-table", _KEYS)
        await instance._tmux_output("set-hook", "-g", "client-attached", arrived)
        if not await _set_pane_input(instance, on=False):
            return False
        for _ in range(_SWEEPS):
            if not await _disconnect_writers(instance, room):
                break
        return True
    except _TmuxTargetGoneError:
        return True
    except (RuntimeError, OSError):
        _logger.warning("could not close typing into a terminal", exc_info=True)
        return False


async def _disconnect_writers(instance: TerminalInstance, room: str) -> bool:
    """Disconnect everyone but viewers, telling them why; whether anyone was there."""
    listed = await instance._tmux_output(
        "list-clients", "-F", f"{_VIEWER} #{{client_control_mode}} #{{client_name}}"
    )
    clients = [line.split(" ", 2) for line in listed.splitlines()]
    writers = [(tab, name) for viewer, tab, name in clients if viewer != "1"]
    for tab, name in writers:
        # A web tab ignores the parting command; its bridge shows the line itself.
        say_why = [] if tab == "1" else _leave_command(room)
        try:
            await instance._tmux_output("detach-client", "-t", name, *say_why)
        except RuntimeError:
            # It left by itself.
            _logger.debug("could not detach a terminal client", exc_info=True)
    return bool(writers)


async def reopen_terminal_typing(instance: TerminalInstance) -> bool:
    """Undo :func:`close_terminal_typing`; whether people can type again."""
    try:
        await instance._tmux_output("set-option", "-gu", "key-table")
        with contextlib.suppress(RuntimeError):
            await instance._tmux_output("set-hook", "-gu", "client-attached")
        return await _set_pane_input(instance, on=True)
    except _TmuxTargetGoneError:
        return True
    except (RuntimeError, OSError):
        _logger.warning("could not reopen typing into a terminal", exc_info=True)
        return False


async def press_in_closed_terminal(instance: TerminalInstance, key: str) -> None:
    """Press the runner's own *key*, such as a stop, in a terminal closed to everyone.

    tmux runs the three steps as one, taking nothing from anyone in between.
    """
    target = instance.tmux_target
    try:
        await instance._tmux_output(
            *("select-pane", "-e", "-t", target, ";"),
            *("send-keys", "-t", target, key, ";"),
            *("select-pane", "-d", "-t", target),
        )
    except _TmuxTargetGoneError:
        return
    except (RuntimeError, OSError):
        # A failed step skips the rest, so input is switched off again by itself.
        _logger.warning("could not press a key in a closed terminal", exc_info=True)
        with contextlib.suppress(RuntimeError, OSError):
            await _set_pane_input(instance, on=False)
