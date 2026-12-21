"""Undoing one agent's work from the room: who may, when, and what it records."""

import asyncio

import pytest

from tests.server._room_copies import CopiesRoom, git
from zof_neutral.errors import ZofNeutralError
from zof_neutral.server.neutral_room_changes import RoomChangesReader
from zof_neutral.server.neutral_room_feed import room_feed
from zof_neutral.server.neutral_room_undo import undo_agent_work
from zof_neutral.server.neutral_rooms import SNAPSHOT_LABEL, encode_member, member_label
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def room(tmp_path):
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")
    room = CopiesRoom(store, tmp_path)
    (room.copy("codex") / "pay.py").write_text("codex\n")
    (room.copy("codex") / "new.py").write_text("new\n")
    (room.copy("claude") / "pay.py").write_text("claude\n")
    return room


async def _undo(room, viewer="theo", key="codex", paths=("new.py", "pay.py"), commit=None):
    conv = room.conversation()
    if commit is None:
        shown = await RoomChangesReader(room).changes(conv)
        commit = next(a.commit for a in shown.authors if a.key == key)
    try:
        return await undo_agent_work(room, None, conv, key, viewer, commit, list(paths))
    finally:
        await asyncio.gather(*room._tasks)


def _refused(room, status, **kwargs):
    with pytest.raises(ZofNeutralError) as refused:
        asyncio.run(_undo(room, **kwargs))
    assert refused.value.http_status == status
    assert (room.copy("codex") / "pay.py").read_text() == "codex\n"
    return str(refused.value)


def test_the_adder_undoes_one_agents_work(room):
    done = asyncio.run(_undo(room, viewer="theo"))

    assert sorted(done.undone) == ["new.py", "pay.py"]
    assert (room.copy("codex") / "pay.py").read_text() == "one\n"
    assert not (room.copy("codex") / "new.py").exists()
    assert (room.copy("claude") / "pay.py").read_text() == "claude\n"
    assert git(room.folder, "status", "--porcelain") == ""


def test_undo_recorded_in_feed_and_said_in_the_room(room):
    asyncio.run(_undo(room))
    entry = next(e for e in room_feed(room, room.conversation()).entries if e.kind == "undone")
    assert (entry.person, [a.name for a in entry.agents]) == ("theo", ["Codex"])
    assert sorted(file.path for file in entry.files) == ["new.py", "pay.py"]
    said = room.store.list_items(room.room, type="message").data
    assert "theo undid Codex's changes to new.py, pay.py." in str(said)
    # The next chip and conflict check start from the copy as the undo left it.
    label = room.store.get_labels(room.sessions["codex"], (SNAPSHOT_LABEL,))[SNAPSHOT_LABEL]
    assert git(room.copy("codex"), "show", f"{label}:pay.py") == "one"


@pytest.mark.parametrize("viewer", ["sam", "leila"])
def test_undo_only_by_the_person_who_added_the_agent(room, viewer):
    # Not even the room's owner: the work is the adder's, and undo would lose it.
    assert "Only the person who added" in _refused(room, 403, viewer=viewer)


def _handed_to_codex(room, adder):
    from zof_neutral.server.neutral_rooms import RoomAgent

    old = RoomAgent("cursor", "cursor-native", adder, None, idle=True, handed_to="codex")
    room.store.set_labels(room.room, {member_label("cursor"): encode_member(old)})


def test_undo_refused_when_the_copy_holds_someone_elses_handed_on_work(room):
    _handed_to_codex(room, "sam")
    assert "handed on" in _refused(room, 409)
    shown = asyncio.run(RoomChangesReader(room).changes(room.conversation(), "theo"))
    codex = next(a for a in shown.authors if a.key == "codex")
    assert (codex.can_undo, "handed on" in (codex.undo_blocked or "")) == (False, True)


def test_undo_allowed_when_the_handed_on_work_was_the_adders_own(room):
    _handed_to_codex(room, "theo")
    assert sorted(asyncio.run(_undo(room)).undone) == ["new.py", "pay.py"]


def test_the_listing_says_why_undo_is_off(room):
    def blocked(viewer, refusal=None):
        shown = asyncio.run(
            RoomChangesReader(room).changes(room.conversation(), viewer, refusal=refusal)
        )
        codex = next(a for a in shown.authors if a.key == "codex")
        return codex.can_undo, codex.undo_blocked

    assert blocked("theo") == (True, None)
    assert blocked("theo", "Undo in the browser, signed in.") == (
        False,
        "Undo in the browser, signed in.",
    )
    can, why = blocked("leila")
    assert not can and "Only the person who added" in why
    room._working[(room.room, "codex")] = 1
    can, why = blocked("theo")
    assert not can and "is working" in why


def test_the_listing_says_who_may_undo_each_agents_work(room):
    def may(viewer):
        shown = asyncio.run(RoomChangesReader(room).changes(room.conversation(), viewer))
        return [author.can_undo for author in shown.authors]

    # Claude Code is the room's own, so its adder is the owner.
    assert [may(v) for v in ("leila", "theo", "sam", None)] == [
        [True, False],
        [False, True],
        [False, False],
        [False, False],
    ]


def test_undo_refused_mid_turn(room, monkeypatch):
    room._working[(room.room, "codex")] = 1
    assert "is working" in _refused(room, 409)
    room._working.clear()
    monkeypatch.setattr(room, "_agent_busy", lambda session: "unknown")
    assert "Couldn't read" in _refused(room, 409)


def test_undo_refused_when_files_changed_since(room):
    async def stale():
        shown = await RoomChangesReader(room).changes(room.conversation())
        commit = next(a.commit for a in shown.authors if a.key == "codex")
        (room.copy("codex") / "new.py").write_text("newer\n")
        await _undo(room, commit=commit)

    with pytest.raises(ZofNeutralError, match="changed since you looked"):
        asyncio.run(stale())
    assert (room.copy("codex") / "new.py").read_text() == "newer\n"


def test_undo_refused_for_an_agent_that_handed_off(room):
    from dataclasses import replace

    codex = room.room_agents(room.conversation())[1]
    handed = replace(codex, idle=True, handed_to="claude")
    room.store.set_labels(room.room, {member_label("codex"): encode_member(handed)})
    assert "handed its work on" in _refused(room, 409, commit="a" * 40)


@pytest.mark.parametrize(
    ("answer", "words"),
    [
        (None, "may have gone back"),
        ({"error": "x", "missing_step": True, "status": 404}, "Update Neutral"),
        ({}, "Couldn't undo"),
    ],
)
def test_undo_never_claims_a_success_it_did_not_get(room, monkeypatch, answer, words):
    call = room._runner_call

    async def broken(session, step, payload):
        return answer if step == "undo_work" else await call(session, step, payload)

    monkeypatch.setattr(room, "_runner_call", broken)
    assert words in _refused(room, 409)


def test_a_turn_waits_for_an_undo_already_running(room):
    """Marked working, the turn holds at the copy lock until the files are back."""

    async def run():
        lock = room.copy_lock(room.room, "codex")
        codex = room.room_agents(room.conversation())[1]
        started = asyncio.Event()

        async def catch_up(*_args):
            started.set()
            return False

        room._catch_up = catch_up
        room._still_allowed = lambda *_args: True
        async with lock:
            turn = asyncio.create_task(room.agent_turn(None, room.room, codex, "go", "theo"))
            while not room._working:
                await asyncio.sleep(0)
            await asyncio.sleep(0.05)
            assert not started.is_set()
        await turn
        assert started.is_set()
        await room.shutdown()

    asyncio.run(run())
