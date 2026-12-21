"""Which work the server asks the room's computer for, and how a refusal reads."""

import asyncio
from types import SimpleNamespace

import pytest

from zof_neutral.errors import ErrorCode, ZofNeutralError
from zof_neutral.server.neutral_room_take import NEEDS_UPDATE, NO_AGENT, take_work
from zof_neutral.server.neutral_rooms import RoomAgent

HAVE = ["a" * 40]
TAKEN = {"commit": "c" * 40, "base": "a" * 40, "files": [{"path": "app.py", "status": "added"}]}
ROOM = SimpleNamespace(id="room-1", labels={}, workspace="/work/shop")
CODEX = RoomAgent(key="codex", harness="codex-native", added_by="u1", session_id="s-codex")


def _changes(answers, commit="d" * 40):
    asked = []

    async def runner_call(session, step, payload):
        asked.append((session, step, payload))
        return answers.pop(0) if answers else None

    async def snapshot(room, agent):
        return commit, True

    changes = SimpleNamespace(
        rooms=SimpleNamespace(_runner_call=runner_call),
        _writers=lambda conv: [CODEX],
        _commit=snapshot,
    )
    return changes, asked


def test_landed_work_is_read_from_the_room_folder():
    changes, asked = _changes([TAKEN])

    taken = asyncio.run(take_work(changes, ROOM, None, HAVE))

    assert taken.what == "landed" and taken.commit == "c" * 40
    assert asked == [
        (
            "room-1",
            "take_work",
            {"have": HAVE, "folder": "/work/shop", "message": "Landed work from a Neutral room"},
        )
    ]


def test_an_agent_is_found_by_name_and_its_own_computer_asked_first():
    changes, asked = _changes([{"error": "Git couldn't read it."}, TAKEN])

    taken = asyncio.run(take_work(changes, ROOM, "CODEX", HAVE))

    assert (taken.what, taken.agent, taken.name) == ("agent", "codex", "Codex")
    assert [(session, payload["commit"]) for session, _, payload in asked] == [
        ("s-codex", "d" * 40),
        ("room-1", "d" * 40),
    ]


def test_an_unknown_agent_is_refused():
    changes, _ = _changes([TAKEN])

    with pytest.raises(ZofNeutralError, match=NO_AGENT):
        asyncio.run(take_work(changes, ROOM, "nobody", HAVE))


def test_an_agent_without_a_finished_turn_has_nothing_to_take():
    changes, _ = _changes([TAKEN], commit=None)

    with pytest.raises(ZofNeutralError, match="hasn't finished a turn"):
        asyncio.run(take_work(changes, ROOM, "codex", HAVE))


@pytest.mark.parametrize(
    ("answer", "code", "message"),
    [
        (None, ErrorCode.RUNNER_UNAVAILABLE, "isn't connected"),
        ({"error": "x", "missing_step": True}, ErrorCode.CONFLICT, NEEDS_UPDATE),
        ({"error": "No shared history.", "refused": True}, ErrorCode.CONFLICT, "No shared"),
        ({"base": "a" * 40}, ErrorCode.CONFLICT, NEEDS_UPDATE),
    ],
)
def test_each_failure_answers_with_a_reason(answer, code, message):
    changes, _ = _changes([answer])

    with pytest.raises(ZofNeutralError, match=message) as raised:
        asyncio.run(take_work(changes, ROOM, None, HAVE))
    assert raised.value.code == code
