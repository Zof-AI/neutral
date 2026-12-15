"""Which of the server's numbered inputs each session's turn is answering, as delivered here.

Kept only in memory, so the agent's shell can't rewrite it, and unknown again after a restart
until the next message. The server decides who sent them; this only says which they were.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, field

from zof_neutral.runner.identity import TURN_INPUTS_HEADER


@dataclass
class _Session:
    #: ``None`` stands for an input the server didn't number, or a turn with no input at all.
    inputs: set[str | None] = field(default_factory=lambda: {None})
    #: Sent while a turn ran. The harness may run them after it, so they count for the next too.
    joined: set[str | None] = field(default_factory=set)
    seen: set[str] = field(default_factory=set)
    #: The harness turn the inputs were recorded for; ``None`` where the runner runs the turns.
    turn: int | None = None
    #: How many inputs joined since, each of which the harness may run as a turn of its own.
    queued: int = 0


class TurnInputs:
    """*current_turn* numbers a session's harness turn: 0 while none runs, and ``None`` when
    the runner starts the session's turns itself."""

    def __init__(self, current_turn: Callable[[str], int | None]) -> None:
        self._current_turn = current_turn
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()

    def note(
        self,
        session_id: str,
        input_id: str,
        identities: Collection[str],
        *,
        idle: bool,
        person: bool,
    ) -> None:
        """Record an input about to be delivered; *idle* when nothing it could join is running."""
        turn = self._current_turn(session_id)
        with self._lock:
            session = self._sessions.setdefault(session_id, _Session())
            # A repeat may belong to an earlier turn, so it can add an input but start nothing.
            new = bool(identities) and session.seen.isdisjoint(identities)
            session.seen.update(identities)
            if idle and new:
                session.inputs = {input_id, *session.joined}
                if person:
                    session.joined = set()
                session.turn = turn
                session.queued = 0
            else:
                session.inputs.add(input_id)
                session.joined.add(input_id)
                session.queued += 1

    def note_unnumbered(self, session_id: str) -> None:
        """Input the server gave no number, or a turn with none, such as a recovery."""
        with self._lock:
            self._sessions.setdefault(session_id, _Session()).inputs.add(None)

    def current(self, session_id: str) -> tuple[str, ...]:
        """The inputs behind the current turn; empty when they aren't certain.

        A harness can start a turn of its own, such as when a background task ends, so a turn
        past the ones these inputs can account for has none.
        """
        with self._lock:
            session = self._sessions.get(session_id)
            if session is None or None in session.inputs:
                return ()
            inputs = tuple(sorted(i for i in session.inputs if i is not None))
            first, last = session.turn, (session.turn or 0) + session.queued
        turn = self._current_turn(session_id)
        if turn is None or first is None:
            return inputs if turn is first else ()
        return inputs if turn != 0 and first <= turn <= last else ()

    def forget(self, session_id: str) -> None:
        with self._lock:
            self._sessions.pop(session_id, None)


_active: TurnInputs | None = None


def activate(inputs: TurnInputs) -> None:
    """Make *inputs* the ones this runner process names on what its agents send."""
    global _active
    _active = inputs


def turn_inputs_header(session_id: str | None) -> dict[str, str]:
    """Headers naming the inputs behind what *session_id*'s agent is sending now."""
    inputs = _active.current(session_id) if _active is not None and session_id else ()
    return {TURN_INPUTS_HEADER: ",".join(inputs)} if inputs else {}
