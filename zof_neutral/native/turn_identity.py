"""The runner turn a server-bound tool request belongs to, carried beside the request."""

from __future__ import annotations

import contextlib
import os
import re
import secrets
import time
from pathlib import Path

#: ``tools/call`` param carrying the runner's turn id; the server never forwards it upstream.
TURN_ID_PARAM = "_zof_neutral_turn_id"
#: Key in a ``/policies/evaluate`` body's ``event.context`` carrying the same id.
TURN_ID_CONTEXT_KEY = "turn_id"

# The native harness's current turn, kept in its bridge directory for hooks and the relay.
_TURN_ID_FILENAME = "native_turn_id"
# Written at Stop; the next prompt starts a new turn only if no tool ran since.
_TURN_ENDED_FILENAME = "native_turn_ended"
# Harnesses whose sub-agents run beside the parent keep one turn file per thread.
_THREAD_TURNS_DIRNAME = "native_turn_threads"
# A thread whose hooks wrote within this window may still be calling tools.
_LIVE_THREAD_S = 600.0
_UNKNOWN = "?"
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
    threads = _live_thread_turns(bridge_dir)
    if threads is not None:
        # Two live threads share one relay, so a call cannot be tied to either's turn.
        return threads[0] if len(threads) == 1 else None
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


def note_native_hook_event(bridge_dir: Path, event: object) -> None:
    """Move the native turn on the harness's own hooks, at the prompt after a real turn end.

    Another Stop hook can block the stop and continue the same turn, so Stop only marks
    the end; any tool hook after it shows the turn went on, and the next prompt keeps the id.
    """
    ended = bridge_dir / _TURN_ENDED_FILENAME
    with contextlib.suppress(OSError):
        if event in _TURN_END_EVENTS:
            ended.touch()
        elif event in _TOOL_EVENTS:
            ended.unlink(missing_ok=True)
        elif event == "UserPromptSubmit" and ended.exists():
            write_native_turn_id(bridge_dir, secrets.token_hex(16))
            ended.unlink(missing_ok=True)


def record_thread_turn_id(bridge_dir: Path, thread: object, turn_id: object) -> None:
    """Record the turn a harness thread's hook named, refreshing that thread as live."""
    threads = bridge_dir / _THREAD_TURNS_DIRNAME
    key = valid_turn_id(thread) or "unknown-thread"
    try:
        threads.mkdir(exist_ok=True)
        _replace_file(threads / key, valid_turn_id(turn_id) or _UNKNOWN)
    except OSError:
        # Without a record the thread cannot be told apart, so no relay call names a turn.
        with contextlib.suppress(OSError):
            _replace_file(threads / "unrecorded", _UNKNOWN)


def _live_thread_turns(bridge_dir: Path) -> list[str | None] | None:
    """Turn ids of threads that wrote recently, or ``None`` for a harness without threads."""
    threads = bridge_dir / _THREAD_TURNS_DIRNAME
    if not threads.is_dir():
        return None
    live: list[str | None] = []
    now = time.time()
    with contextlib.suppress(OSError):
        for entry in threads.iterdir():
            if entry.name.startswith("."):
                continue
            try:
                if now - entry.stat().st_mtime > _LIVE_THREAD_S:
                    continue
                live.append(valid_turn_id(entry.read_text().strip()))
            except OSError:
                live.append(None)
    return live
