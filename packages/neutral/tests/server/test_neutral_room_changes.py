"""The room's work that hasn't landed, by file and author, read from real agent copies."""

import asyncio

import pytest

from tests.server._room_copies import CopiesRoom, git
from zof_neutral.errors import ZofNeutralError
from zof_neutral.server import neutral_room_changes
from zof_neutral.server.neutral_room_changes import (
    NEEDS_UPDATE,
    NOT_READABLE,
    AgentWork,
    RoomChangesReader,
    merge_changes,
)
from zof_neutral.server.neutral_rooms import (
    MAIN_LABEL,
    SNAPSHOT_LABEL,
    RoomAgent,
    encode_member,
    member_label,
)
from zof_neutral.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


@pytest.fixture
def room(tmp_path, monkeypatch):
    monkeypatch.setattr(neutral_room_changes, "_FRESH_S", 0.0)
    store = SqlAlchemyConversationStore(f"sqlite:///{tmp_path / 'rooms.db'}")
    return CopiesRoom(store, tmp_path)


def _changes(reader, room):
    return asyncio.run(reader.changes(room.conversation()))


def _file(reader, room, path, author):
    return asyncio.run(reader.file(room.conversation(), path, author))


def _by_path(changes):
    return {
        file.path: {author.key: author.change for author in file.authors} for file in changes.files
    }


def _file_row(path, change="modified"):
    return {"path": path, "change": change, "additions": 1, "deletions": 0, "version": "v"}


def test_merge_changes_marks_every_author_of_a_file():
    files = merge_changes(
        {
            "claude": AgentWork("a", "b", [_file_row("pay.py"), _file_row("b.py", "added")]),
            "codex": AgentWork("c", "b", [_file_row("pay.py", "deleted")]),
        }
    )
    assert [(f.path, [(a.key, a.change) for a in f.authors]) for f in files] == [
        ("b.py", [("claude", "added")]),
        ("pay.py", [("claude", "modified"), ("codex", "deleted")]),
    ]


def test_changes_name_the_agent_and_the_person_behind_every_file(room):
    (room.copy("claude") / "pay.py").write_text("claude\n")
    (room.copy("codex") / "pay.py").write_text("codex\n")
    (room.copy("codex") / "new.py").write_text("new\n")

    found = _changes(RoomChangesReader(room), room)

    assert _by_path(found) == {
        "new.py": {"codex": "added"},
        "pay.py": {"claude": "modified", "codex": "modified"},
    }
    assert [(a.key, a.name, a.added_by_name, a.files) for a in found.authors] == [
        ("claude", "Claude Code", "leila", 1),
        ("codex", "Codex", "theo", 2),
    ]
    assert found.unavailable == []
    # Paths are the repository's own, never a folder on someone's computer.
    assert str(room.folder.parent) not in found.model_dump_json()


def test_a_sleeping_agents_last_turn_is_read_through_an_awake_one(room):
    (room.copy("codex") / "new.py").write_text("new\n")
    session = room.sessions["codex"]
    codex = room.room_agents(room.conversation())[1]
    commit = asyncio.run(room.snapshot(room.room, codex))["commit"]
    room.store.set_labels(session, {SNAPSHOT_LABEL: commit})
    room.asleep.add(session)

    reader = RoomChangesReader(room)
    found = _changes(reader, room)

    assert _by_path(found) == {"new.py": {"codex": "added"}}
    after = _file(reader, room, "new.py", "codex")
    assert (after.before.missing, after.after.text) == (True, "new\n")


def test_changes_lists_offline_writer_as_unavailable(room):
    room.asleep.add(room.sessions["codex"])
    found = _changes(RoomChangesReader(room), room)
    assert [(a.key, a.reason) for a in found.unavailable] == [
        ("codex", "This agent hasn't finished a turn yet.")
    ]


def test_a_sleeping_room_keeps_its_last_read_and_says_when(room):
    (room.copy("codex") / "new.py").write_text("new\n")
    room.store.set_labels(room.sessions["codex"], {SNAPSHOT_LABEL: "a" * 40})
    room.store.set_labels(room.sessions["claude"], {SNAPSHOT_LABEL: "b" * 40})
    reader = RoomChangesReader(room)
    awake = _changes(reader, room)
    room.asleep |= set(room.workspaces)

    asleep = _changes(reader, room)
    assert (asleep.files, asleep.as_of) == (awake.files, awake.as_of)
    # A server that never read the room can't say anything about its work.
    fresh = _changes(RoomChangesReader(room), room)
    assert fresh.files == []
    assert {a.reason for a in fresh.unavailable} == {NOT_READABLE}


def test_an_older_runner_is_unavailable_never_no_changes(room, monkeypatch):
    call = room._runner_call

    async def older(session, step, payload):
        if step == "room_work":
            return {"error": "x", "missing_step": True, "status": 404}
        return await call(session, step, payload)

    monkeypatch.setattr(room, "_runner_call", older)
    found = _changes(RoomChangesReader(room), room)
    assert found.authors == []
    assert {a.reason for a in found.unavailable} == {NEEDS_UPDATE}


def test_agents_without_their_own_copy_are_left_out(room):
    """The room's own agent before it has a copy, and one that handed its work on."""
    codex = room.room_agents(room.conversation())[1]
    handed = RoomAgent(**{**vars(codex), "idle": True, "handed_to": "claude"})
    room.store.set_labels(room.room, {member_label("codex"): encode_member(handed)})
    room.store.delete_label(room.room, MAIN_LABEL)
    (room.folder / "pay.py").write_text("someone's own edit\n")

    found = _changes(RoomChangesReader(room), room)
    assert (found.authors, found.files, found.unavailable) == ([], [], [])


def test_changes_file_returns_base_and_after(room):
    (room.copy("claude") / "pay.py").write_text("claude\n")
    git(room.copy("claude"), "commit", "-am", "claude")
    (room.copy("claude") / "pay.py").write_text("claude twice\n")
    (room.copy("claude") / "old.py").unlink()
    (room.copy("claude") / "logo.bin").write_bytes(b"\x00\x01")
    reader = RoomChangesReader(room)

    pay = _file(reader, room, "pay.py", "claude")
    assert (pay.before.text, pay.after.text) == ("one\n", "claude twice\n")
    old = _file(reader, room, "old.py", "claude")
    assert (old.before.text, old.after.missing) == ("old\n", True)
    assert _file(reader, room, "logo.bin", "claude").after.binary is True


@pytest.mark.parametrize(
    ("path", "author"), [("pay.py", "nobody"), ("old.py", "claude"), ("../room/pay.py", "claude")]
)
def test_changes_file_outside_the_listing_is_not_found(room, path, author):
    (room.copy("claude") / "pay.py").write_text("claude\n")
    with pytest.raises(ZofNeutralError) as refused:
        _file(RoomChangesReader(room), room, path, author)
    assert refused.value.http_status == 404
