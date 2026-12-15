"""The runner turn a server-bound tool request belongs to, carried beside the request."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
from pathlib import Path

#: ``tools/call`` param carrying the runner's turn id; the server never forwards it upstream.
TURN_ID_PARAM = "_zof_neutral_turn_id"
#: Key in a ``/policies/evaluate`` body's ``event.context`` carrying the same id.
TURN_ID_CONTEXT_KEY = "turn_id"
#: ``tools/call`` param listing earlier turns whose untrusted results still apply.
CARRIED_TURN_IDS_PARAM = "_zof_neutral_carried_turn_ids"
#: Key in ``event.context`` carrying the same list.
CARRIED_TURN_IDS_CONTEXT_KEY = "carried_turn_ids"
#: More carried turns than this and the request names no turn at all (fail closed).
MAX_CARRIED_TURN_IDS = 8

# The native harness's current turn, kept in its bridge directory for hooks and the relay.
_TURN_ID_FILENAME = "native_turn_id"
# Written at Stop; the next prompt starts a new turn only if no tool ran since.
_TURN_ENDED_FILENAME = "native_turn_ended"
# The ended marker's text when that Stop came from a turn another Stop hook had continued.
_CONTINUED = "continued"
# Earlier turns still carried by the current one; the overflow text means name no turn.
_TURN_CARRY_FILENAME = "native_turn_carry"
_CARRY_OVERFLOW = "overflow"
_TURN_ID_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")

_TURN_END_EVENTS = frozenset({"Stop", "StopFailure"})
_TOOL_EVENTS = frozenset({"PreToolUse", "PostToolUse", "PostToolUseFailure"})


def valid_turn_id(value: object) -> str | None:
    """Return *value* if it is a well-formed turn id, else ``None`` (callers treat as unknown)."""
    if isinstance(value, str) and _TURN_ID_RE.fullmatch(value):
        return value
    return None


def _replace_file(path: Path, text: str) -> None:
    # Atomic, so a concurrent reader sees the old text or the new; hooks answer on
    # stdout, so failures stay silent and leave the caller's fail-closed fallback.
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}")
    try:
        tmp.write_text(text)
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def read_native_turn_id(bridge_dir: Path) -> str | None:
    """Read the turn a relay call belongs to; unknown (``None``) when it cannot be told."""
    try:
        return valid_turn_id((bridge_dir / _TURN_ID_FILENAME).read_text().strip())
    except OSError:
        return None


def write_native_turn_id(bridge_dir: Path, turn_id: str | None) -> None:
    """Record the harness's own turn id, or forget it when the harness gave none."""
    path = bridge_dir / _TURN_ID_FILENAME
    checked = valid_turn_id(turn_id)
    try:
        if checked is None:
            path.unlink(missing_ok=True)
        elif read_native_turn_id(bridge_dir) != checked:
            _replace_file(path, checked)
    except OSError:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)


def ensure_native_turn_id(bridge_dir: Path) -> str | None:
    """Return the native turn id, starting one if the session has none yet."""
    current = read_native_turn_id(bridge_dir)
    if current is not None:
        return current
    # Create only if absent, so two first hooks running at once agree on one id.
    tmp = bridge_dir / f".{_TURN_ID_FILENAME}.{secrets.token_hex(4)}"
    with contextlib.suppress(OSError):
        tmp.write_text(secrets.token_hex(16))
        with contextlib.suppress(FileExistsError):
            os.link(tmp, bridge_dir / _TURN_ID_FILENAME)
    with contextlib.suppress(OSError):
        tmp.unlink()
    return read_native_turn_id(bridge_dir)


def read_native_turn(bridge_dir: Path) -> tuple[str | None, tuple[str, ...]]:
    """The current turn and the earlier turns it carries; no turn when the carry overflowed."""
    turn = read_native_turn_id(bridge_dir)
    try:
        text = (bridge_dir / _TURN_CARRY_FILENAME).read_text().strip()
    except FileNotFoundError:
        return turn, ()
    except OSError:
        return None, ()
    carried = tuple(text.split())
    if text == _CARRY_OVERFLOW or any(valid_turn_id(t) is None for t in carried):
        return None, ()
    return turn, carried


def _rotate(bridge_dir: Path, *, continued: bool) -> None:
    """Start a new turn that carries the old one, and the old carry if that turn was continued.

    A blocked Stop and a queued prompt can rotate mid-turn, so the old turn's results must
    still count for one turn; a chain of continued turns keeps every link.
    """
    old = read_native_turn_id(bridge_dir)
    carry = [old] if old else []
    if continued:
        try:
            previous = (bridge_dir / _TURN_CARRY_FILENAME).read_text().split()
        except FileNotFoundError:
            previous = []
        if _CARRY_OVERFLOW in previous:
            carry = [_CARRY_OVERFLOW]
        else:
            carry = [*previous, *carry]
    if len(carry) > MAX_CARRIED_TURN_IDS:
        carry = [_CARRY_OVERFLOW]
    path = bridge_dir / _TURN_CARRY_FILENAME
    # Written before the new id, so no reader sees the new turn without its carry; a failed
    # write raises and leaves the old turn in place.
    if carry:
        _replace_file(path, " ".join(carry))
    else:
        path.unlink(missing_ok=True)
    write_native_turn_id(bridge_dir, secrets.token_hex(16))


def note_native_hook_event(
    bridge_dir: Path,
    event: object,
    *,
    child: bool = False,
    agents_running: bool = False,
    stop_hook_active: bool = False,
) -> None:
    """Move the native turn on the parent's own hooks, at the prompt after a real turn end.

    Another Stop hook can block the stop and continue the same turn, and a background agent
    can outlive it, so Stop only marks the end and either case keeps the id.
    """
    ended = bridge_dir / _TURN_ENDED_FILENAME
    with contextlib.suppress(OSError):
        if event in _TOOL_EVENTS or (event in _TURN_END_EVENTS and agents_running):
            # Tool activity after Stop, from the parent or a child, means work goes on.
            ended.unlink(missing_ok=True)
        elif child:
            return
        elif event in _TURN_END_EVENTS:
            _replace_file(ended, _CONTINUED if stop_hook_active else "")
        elif event == "UserPromptSubmit" and ended.exists():
            _rotate(bridge_dir, continued=ended.read_text().strip() == _CONTINUED)
            ended.unlink(missing_ok=True)


def stamp_native_turn(context: dict[str, object], bridge_dir: Path) -> None:
    """Name the native turn, starting one if needed, and its carried turns on a hook context."""
    ensure_native_turn_id(bridge_dir)
    turn, carried = read_native_turn(bridge_dir)
    if turn is not None:
        context[TURN_ID_CONTEXT_KEY] = turn
    if carried:
        context[CARRIED_TURN_IDS_CONTEXT_KEY] = list(carried)
