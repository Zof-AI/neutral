"""The runner turn a server-bound tool request belongs to, carried beside the request."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import threading
from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

#: ``tools/call`` param carrying the runner's turn id; the server never forwards it upstream.
TURN_ID_PARAM = "_zof_neutral_turn_id"
#: Key in a ``/policies/evaluate`` body's ``event.context`` carrying the same id.
TURN_ID_CONTEXT_KEY = "turn_id"
#: ``tools/call`` param listing earlier turns whose untrusted results still apply.
CARRIED_TURN_IDS_PARAM = "_zof_neutral_carried_turn_ids"
#: Key in ``event.context`` carrying the same list.
CARRIED_TURN_IDS_CONTEXT_KEY = "carried_turn_ids"
#: The same param and keys for a turn the runner names itself, for a harness that keeps none
#: (OpenCode, Pi). A server that doesn't read them sees no turn and treats the call as untrusted.
RUNNER_TURN_ID_PARAM = "_zof_neutral_runner_turn_id"
RUNNER_TURN_ID_CONTEXT_KEY = "runner_turn_id"
RUNNER_CARRIED_TURN_IDS_PARAM = "_zof_neutral_runner_carried_turn_ids"
RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY = "runner_carried_turn_ids"
#: Every ``tools/call`` param naming a turn.
TURN_PARAMS = (
    TURN_ID_PARAM,
    CARRIED_TURN_IDS_PARAM,
    RUNNER_TURN_ID_PARAM,
    RUNNER_CARRIED_TURN_IDS_PARAM,
)
_TURN_CONTEXT_KEYS = (
    TURN_ID_CONTEXT_KEY,
    CARRIED_TURN_IDS_CONTEXT_KEY,
    RUNNER_TURN_ID_CONTEXT_KEY,
    RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY,
)
#: Past this the runner carries ``RUNNER_START_TURN`` instead, and a hook's file names no turn.
MAX_CARRIED_TURN_IDS = 8
#: Field on a message the server forwards to the runner: a person wrote it, not an agent,
#: workflow or runner. The server always sets or removes it, so no caller can supply it.
PERSON_INPUT_FIELD = "person_input"
#: Stands for turns the runner can't list: those named before this process, or too many to
#: carry. While it is named or carried, any turn the server flagged as untrusted counts.
RUNNER_START_TURN = "runner_start"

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


def _read_bridge_text(path: Path) -> str:
    """Read a bridge file the agent can write; undecodable bytes become U+FFFD, never an id.

    :raises OSError: when the file cannot be read.
    """
    return path.read_bytes().decode("utf-8", errors="replace")


def read_native_turn_id(bridge_dir: Path) -> str | None:
    """Read the turn a relay call belongs to; unknown (``None``) when it cannot be told."""
    try:
        return valid_turn_id(_read_bridge_text(bridge_dir / _TURN_ID_FILENAME).strip())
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
        text = _read_bridge_text(bridge_dir / _TURN_CARRY_FILENAME).strip()
    except FileNotFoundError:
        return turn, ()
    except OSError:
        return None, ()
    carried = tuple(text.split())
    if text == _CARRY_OVERFLOW or any(valid_turn_id(t) is None for t in carried):
        return None, ()
    return turn, carried


@dataclass
class _RunnerTurns:
    carried_in: list[str] = field(default_factory=list)
    # A new record starts as if it had just named the turns before it.
    named: list[str] = field(default_factory=lambda: [RUNNER_START_TURN])
    # Never trimmed, so an old message delivered again can't count as new.
    person_messages: set[str] = field(default_factory=set)
    # The turn itself, for a harness that keeps none on disk.
    runner_turn: str = field(default_factory=lambda: secrets.token_hex(16))


# The runner's own record of the turns it named per bridge dir. The agent's shell can rewrite
# the bridge files, so a rewrite may add carried turns but never drop one it already named.
_runner_turns: dict[str, _RunnerTurns] = {}
_runner_turns_lock = threading.Lock()


def _runner_entry(bridge_dir: Path) -> _RunnerTurns:
    return _runner_turns.setdefault(os.path.abspath(bridge_dir), _RunnerTurns())


def _unique(turns: Iterable[str]) -> list[str]:
    return list(dict.fromkeys(turns))


def _bounded(turns: Iterable[str]) -> list[str]:
    """Drop repeats; a list too long to carry becomes the marker that covers every turn."""
    unique = _unique(turns)
    return unique if len(unique) <= MAX_CARRIED_TURN_IDS else [RUNNER_START_TURN]


def note_person_message(
    bridge_dir: Path, identities: Collection[str], *, session_idle: bool
) -> None:
    """Start a turn for a person's message this runner is about to deliver to an idle session.

    The only place an earlier turn is dropped. The agent holds the relay token and can post any
    hook event, so hooks and relay requests must never call this. What the last turn named is
    carried for one more. A message counts once however often it is delivered, a steer never,
    and one with no identity can't be told from a repeat.
    """
    with _runner_turns_lock:
        entry = _runner_entry(bridge_dir)
        is_new = bool(identities) and entry.person_messages.isdisjoint(identities)
        entry.person_messages.update(identities)
        if is_new and session_idle:
            entry.carried_in = entry.named
            entry.named = []
            entry.runner_turn = secrets.token_hex(16)


def name_runner_turn(
    bridge_dir: Path, *, runner_named: bool = False
) -> tuple[str | None, tuple[str, ...]]:
    """The turn a runner request names, carrying every turn it named since the last turn start.

    A missing or damaged file names no turn, so the server treats the request as untrusted.
    With *runner_named*, for a harness that keeps no turn file, the turn lives here alone.
    """
    turn, carried = (None, ()) if runner_named else read_native_turn(bridge_dir)
    if turn is None and not runner_named:
        return None, ()
    with _runner_turns_lock:
        entry = _runner_entry(bridge_dir)
        turn = turn or entry.runner_turn
        entry.carried_in = _bounded([*entry.carried_in, *carried])
        if turn not in entry.named:
            entry.named = _bounded([*entry.named, turn])
        earlier = [t for t in _unique([*entry.carried_in, *entry.named]) if t != turn]
        return turn, tuple(_bounded(earlier))


def turn_params(runner_named: bool) -> tuple[str, str]:
    """The ``tools/call`` params for a turn and its carried turns."""
    if runner_named:
        return RUNNER_TURN_ID_PARAM, RUNNER_CARRIED_TURN_IDS_PARAM
    return TURN_ID_PARAM, CARRIED_TURN_IDS_PARAM


def requested_turn(source: Mapping[str, object], *, params: bool) -> tuple[object, object]:
    """The raw turn id and carried turns a request names, from its params or hook context."""
    if params:
        runner_keys, keys = turn_params(True), turn_params(False)
    else:
        runner_keys = (RUNNER_TURN_ID_CONTEXT_KEY, RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY)
        keys = (TURN_ID_CONTEXT_KEY, CARRIED_TURN_IDS_CONTEXT_KEY)
    turn_key, carried_key = runner_keys if runner_keys[0] in source else keys
    return source.get(turn_key), source.get(carried_key)


def forget_turn(context: dict[str, object]) -> None:
    """Name no turn on a hook context, so the server treats the event as untrusted."""
    for key in _TURN_CONTEXT_KEYS:
        context.pop(key, None)


def stamp_runner_turn(
    context: dict[str, object], bridge_dir: Path, *, runner_named: bool = False
) -> None:
    """Name the runner's view of the turn on a hook context it forwards, or no turn at all."""
    forget_turn(context)
    turn, carried = name_runner_turn(bridge_dir, runner_named=runner_named)
    turn_key, carried_key = (
        (RUNNER_TURN_ID_CONTEXT_KEY, RUNNER_CARRIED_TURN_IDS_CONTEXT_KEY)
        if runner_named
        else (TURN_ID_CONTEXT_KEY, CARRIED_TURN_IDS_CONTEXT_KEY)
    )
    if turn is not None:
        context[turn_key] = turn
    if carried:
        context[carried_key] = list(carried)


def _rotate(bridge_dir: Path, *, continued: bool) -> None:
    """Start a new turn that carries the old one, and the old carry if that turn was continued.

    A blocked Stop and a queued prompt can rotate mid-turn, so the old turn's results must
    still count for one turn; a chain of continued turns keeps every link.
    """
    old = read_native_turn_id(bridge_dir)
    carry = [old] if old else []
    if continued:
        try:
            previous = _read_bridge_text(bridge_dir / _TURN_CARRY_FILENAME).split()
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
            _rotate(bridge_dir, continued=_read_bridge_text(ended).strip() == _CONTINUED)
            ended.unlink(missing_ok=True)


def stamp_native_turn(context: dict[str, object], bridge_dir: Path) -> None:
    """Name the native turn, starting one if needed, and its carried turns on a hook context."""
    ensure_native_turn_id(bridge_dir)
    turn, carried = read_native_turn(bridge_dir)
    if turn is not None:
        context[TURN_ID_CONTEXT_KEY] = turn
    if carried:
        context[CARRIED_TURN_IDS_CONTEXT_KEY] = list(carried)
