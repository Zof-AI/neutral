"""The runner names a turn's inputs only when it knows every one of them."""

from __future__ import annotations

import pytest

from zof_neutral.runner.turn_inputs import TurnInputs


class Harness:
    """A session whose harness numbers its own turns; ``turn`` is ``None`` for one without."""

    def __init__(self, turn: int | None = None) -> None:
        self.turn = turn
        self.inputs = TurnInputs(lambda _session: self.turn)

    def note(self, name: str, *, idle: bool = True, person: bool = True, ids=None) -> None:
        self.inputs.note("s", name, {name} if ids is None else ids, idle=idle, person=person)

    def current(self) -> tuple[str, ...]:
        return self.inputs.current("s")


def test_a_turn_names_the_message_that_started_it() -> None:
    chat = Harness()
    assert chat.current() == ()
    chat.note("m1")
    assert chat.current() == ("m1",)
    assert chat.inputs.current("other") == ()
    chat.note("m2")
    assert chat.current() == ("m2",)
    chat.inputs.forget("s")
    assert chat.current() == ()


def test_a_message_that_joins_counts_for_that_turn_and_the_next() -> None:
    chat = Harness()
    chat.note("m1")
    chat.note("m2", idle=False)
    assert chat.current() == ("m1", "m2")
    chat.note("m3")
    assert chat.current() == ("m2", "m3")
    chat.note("m4")
    assert chat.current() == ("m4",)


def test_a_notice_does_not_hide_an_earlier_queued_message() -> None:
    chat = Harness()
    chat.note("m1")
    chat.note("m2", idle=False)
    chat.note("notice", person=False)
    chat.note("m3")
    assert "m2" in chat.current()


def test_a_turn_without_a_numbered_message_names_none() -> None:
    chat = Harness()
    chat.note("m1")
    chat.inputs.note_unnumbered("s")  # a recovery, or input from an older server
    assert chat.current() == ()
    chat.note("m2")
    assert chat.current() == ("m2",)


@pytest.mark.parametrize("ids", [{"m1"}, set()])
def test_a_repeated_or_unidentified_message_starts_no_turn(ids: set[str]) -> None:
    chat = Harness()
    chat.note("m1")
    chat.note("m2")
    chat.note("m1-again", ids=ids)
    assert chat.current() == ("m1-again", "m2")


def test_a_turn_the_harness_started_itself_names_none() -> None:
    chat = Harness(turn=4)
    chat.note("m1")
    assert chat.current() == ("m1",)
    chat.turn = 0  # nothing is running
    assert chat.current() == ()
    chat.turn = 5  # a background task woke the agent
    assert chat.current() == ()


def test_a_queued_message_may_run_as_the_next_harness_turn() -> None:
    chat = Harness(turn=4)
    chat.note("m1")
    chat.note("m2", idle=False)
    chat.turn = 5
    assert chat.current() == ("m1", "m2")
    chat.turn = 6
    assert chat.current() == ()
