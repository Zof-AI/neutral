"""Undoing an agent's unlanded work in its own copy, and only what a person was shown."""

import asyncio

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests.runner.test_neutral_room_git_work import AUTHOR, ROOM_ON, _git, _snap
from tests.runner.test_neutral_room_git_work import room as room
from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    combine,
    land,
    register_neutral_room_routes,
    room_work,
    snapshot,
    undo_work,
)
from zof_neutral.server.feature_flags import FeatureFlags


def _undo(tree, folder, commit, paths, key="claude"):
    return asyncio.run(undo_work(tree, "r", key, commit, paths, str(folder), ""))


def _work(tree):
    (tree / "pay.py").write_text("one\ntwo\nthree\n")
    _git(tree, "commit", "-am", "three")
    (tree / "pay.py").write_text("uncommitted\n")
    (tree / "new.py").write_text("new\n")
    (tree / "old.py").unlink()


def test_undo_puts_back_committed_unsaved_new_and_deleted_files(room):
    folder, claude, codex = room
    _work(claude)
    (codex / "pay.py").write_text("codex\n")
    commit = _snap(claude, "claude")

    done = _undo(claude, folder, commit, ["pay.py", "new.py", "old.py"])

    assert sorted(done["undone"]) == ["new.py", "old.py", "pay.py"]
    assert (claude / "pay.py").read_text() == "one\ntwo\n"
    assert (claude / "old.py").read_text() == "x\n"
    assert not (claude / "new.py").exists()
    again = asyncio.run(room_work(claude, "r", {"claude": _snap(claude, "claude")}, str(folder)))
    assert again["work"]["claude"]["files"] == []
    # The other agent and the room folder are untouched, and the undone work is still in git.
    assert (codex / "pay.py").read_text() == "codex\n"
    assert _git(folder, "status", "--porcelain") == ""
    assert _git(claude, "show", f"refs/neutral/undone/{commit}:new.py") == "new"


def test_undo_one_file_leaves_the_others(room):
    folder, claude, _ = room
    _work(claude)
    _undo(claude, folder, _snap(claude, "claude"), ["pay.py"])
    assert (claude / "pay.py").read_text() == "one\ntwo\n"
    assert (claude / "new.py").read_text() == "new\n"


def test_undo_refuses_when_a_file_changed_since_it_was_shown(room):
    folder, claude, _ = room
    _work(claude)
    commit = _snap(claude, "claude")
    (claude / "new.py").write_text("newer\n")
    with pytest.raises(RoomGitError, match="changed since you looked"):
        _undo(claude, folder, commit, ["pay.py", "new.py"])
    assert (claude / "pay.py").read_text() == "uncommitted\n"
    assert (claude / "new.py").read_text() == "newer\n"


@pytest.mark.parametrize("path", [".env", "earlier.py", "missing.py"])
def test_undo_refuses_files_that_are_not_the_agents_listed_work(room, path):
    folder, claude, _ = room
    (claude / ".gitignore").write_text(".env\n")
    (claude / ".env").write_text("LOCAL=1\n")
    commit = _snap(claude, "claude")
    with pytest.raises(RoomGitError):
        _undo(claude, folder, commit, [path])
    assert (claude / ".env").read_text() == "LOCAL=1\n"


def test_undo_never_writes_the_room_folder(room):
    folder, _, _ = room
    (folder / "pay.py").write_text("a person's edit\n")
    commit = asyncio.run(snapshot(folder, "refs/neutral/view/r/claude"))["commit"]
    with pytest.raises(RoomGitError, match="only through Land"):
        _undo(folder, folder, commit, ["pay.py"])
    with pytest.raises(RoomGitError):
        asyncio.run(undo_work(folder, "r", "claude", commit, ["pay.py"], None, ""))
    assert (folder / "pay.py").read_text() == "a person's edit\n"


def test_undo_after_a_land_goes_back_to_the_landed_work(room):
    folder, claude, codex = room
    (claude / "pay.py").write_text("landed\n")
    commits = [_snap(claude, "claude"), _snap(codex, "codex")]
    merged = asyncio.run(combine(claude, commits))["commit"]
    asyncio.run(land(folder, folder, merged, _git(folder, "rev-parse", "HEAD")))
    (claude / "pay.py").write_text("after\n")
    (claude / "late.py").write_text("late\n")
    commit = asyncio.run(snapshot(claude, "refs/neutral/view/r/claude", AUTHOR))["commit"]

    done = _undo(claude, folder, commit, ["pay.py"])

    assert done == {"undone": ["pay.py"], "landed": True}
    assert (claude / "pay.py").read_text() == "landed\n"


def test_undo_that_stops_partway_says_so(room, monkeypatch):
    folder, claude, _ = room
    _work(claude)
    commit = _snap(claude, "claude")

    def partly(top, paths, source="HEAD"):
        (top / "new.py").unlink()
        raise RoomGitError("Zof couldn't remove a new file in the agent's copy.")

    monkeypatch.setattr(neutral_room_git, "_restore_sync", partly)
    with pytest.raises(RoomGitError, match="only some files went back"):
        _undo(claude, folder, commit, ["pay.py", "new.py"])


def test_route_is_off_without_collaboration(room):
    folder, claude, _ = room
    _work(claude)
    body = {
        "room": "r",
        "key": "claude",
        "commit": _snap(claude, "claude"),
        "paths": ["new.py"],
        "folder": str(folder),
    }

    async def workspace_for(session_id):
        return str(claude)

    for features, status in ((FeatureFlags(), 409), (ROOM_ON, 200)):
        app = FastAPI()
        register_neutral_room_routes(app, workspace_for, features=features)
        answer = TestClient(app).post("/v1/sessions/s/neutral/undo_work", json=body)
        assert answer.status_code == status, answer.text
    assert not (claude / "new.py").exists()
