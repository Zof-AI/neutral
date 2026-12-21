"""Carry: the room agent's edits move from the room folder into its own copy, never lost."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner import neutral_room_carry
from zof_neutral.runner.neutral_room_carry import carry_edits
from zof_neutral.runner.neutral_room_git import RoomGitError

REF = "refs/neutral/room1/carried"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def room(tmp_path):
    """A room folder with a commit, and the room agent's own copy (a worktree) of it."""
    folder = tmp_path / "room"
    folder.mkdir()
    _git(folder, "init", "-b", "main")
    _git(folder, "config", "user.email", "dev@example.com")
    _git(folder, "config", "user.name", "Dev")
    (folder / "app.py").write_text("print('v1')\n")
    (folder / "old.py").write_text("gone\n")
    (folder / ".gitignore").write_text("*.log\n")
    _git(folder, "add", ".")
    _git(folder, "commit", "-m", "base")
    lane = tmp_path / "lane"
    _git(folder, "worktree", "add", "-q", "-b", "neutral/room1/main", str(lane))
    return folder.resolve(), lane.resolve()


def _edit(folder: Path) -> None:
    (folder / "app.py").write_text("print('v2')\n")
    (folder / "old.py").unlink()
    (folder / "pkg").mkdir()
    (folder / "pkg" / "new.py").write_text("x = 1\n")
    (folder / "debug.log").write_text("ignored\n")


def _status(path: Path) -> str:
    return _git(path, "status", "--porcelain", "--untracked-files=all")


def test_moves_edits_untracked_files_and_deletions_into_the_copy(room):
    folder, lane = room
    _edit(folder)

    result = asyncio.run(carry_edits(lane, folder, REF))

    assert result["carried"] is True and result["cleared"] is True
    assert (lane / "app.py").read_text() == "print('v2')\n"
    assert not (lane / "old.py").exists()
    assert (lane / "pkg" / "new.py").read_text() == "x = 1\n"
    # The copy's edits stay uncommitted work on its own branch, not a commit on the base.
    assert _git(lane, "rev-parse", "HEAD") == _git(folder, "rev-parse", "HEAD")
    assert _git(folder, "log", "--format=%s", "main") == "base"
    # The room folder is clean for Land; ignored files were never the agent's work to move.
    assert _status(folder) == ""
    assert (folder / "debug.log").exists()
    # A copy of the moved work stays reachable under the ref.
    assert _git(folder, "show", f"{REF}:pkg/new.py") == "x = 1"


def test_a_clean_room_folder_carries_nothing(room):
    folder, lane = room

    assert asyncio.run(carry_edits(lane, folder, REF)) == {"carried": False}
    assert _status(lane) == ""


def _cache(path: Path) -> None:
    (path / "__pycache__").mkdir()
    (path / "__pycache__" / "app.cpython-313.pyc").write_bytes(b"\x00")
    (path / ".DS_Store").write_bytes(b"\x00")


def test_cache_files_alone_carry_nothing_and_stay_in_the_room_folder(room):
    """Tools write caches without a .gitignore; Land ignores them, so moving them isn't news."""
    folder, lane = room
    _cache(folder)

    assert asyncio.run(carry_edits(lane, folder, REF)) == {"carried": False}
    assert (folder / "__pycache__" / "app.cpython-313.pyc").exists()
    assert not (lane / "__pycache__").exists()


def test_edits_move_without_the_cache_files_beside_them(room):
    folder, lane = room
    _edit(folder)
    _cache(folder)
    _cache(lane)

    result = asyncio.run(carry_edits(lane, folder, REF))

    assert result["carried"] is True and result["cleared"] is True
    assert (lane / "app.py").read_text() == "print('v2')\n"
    assert (folder / ".DS_Store").exists()
    assert "__pycache__" not in _git(folder, "show", "--stat", "--format=", REF)


def test_a_copy_with_its_own_changes_is_refused_and_nothing_moves(room):
    folder, lane = room
    _edit(folder)
    (lane / "mine.py").write_text("mine\n")

    with pytest.raises(RoomGitError, match="already has changes"):
        asyncio.run(carry_edits(lane, folder, REF))

    assert (folder / "pkg" / "new.py").exists()
    assert not (folder / "old.py").exists()
    assert not (lane / "pkg").exists()


def test_a_patch_that_does_not_apply_leaves_both_untouched(room):
    folder, lane = room
    # The copy starts from another commit, where the edited line differs.
    (lane / "app.py").write_text("print('other')\n")
    _git(lane, "commit", "-qam", "other")
    _edit(folder)

    with pytest.raises(RoomGitError, match="still in the room folder"):
        asyncio.run(carry_edits(lane, folder, REF))

    assert (folder / "app.py").read_text() == "print('v2')\n"
    assert (folder / "pkg" / "new.py").exists()
    assert _status(lane) == ""


def test_edits_made_while_carrying_keep_the_room_folder_as_it_is(room, monkeypatch):
    folder, lane = room
    _edit(folder)
    applied = neutral_room_carry._apply

    def apply_then_edit(*args):
        applied(*args)
        (folder / "late.py").write_text("late\n")

    monkeypatch.setattr(neutral_room_carry, "_apply", apply_then_edit)

    result = asyncio.run(carry_edits(lane, folder, REF))

    assert result == {**result, "carried": True, "cleared": False}
    assert (folder / "pkg" / "new.py").exists() and (folder / "late.py").exists()
    assert (lane / "pkg" / "new.py").exists()


def test_a_folder_of_another_repository_is_refused(room, tmp_path):
    _folder, lane = room
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-b", "main")
    _git(other, "config", "user.email", "dev@example.com")
    _git(other, "config", "user.name", "Dev")
    _git(other, "commit", "-q", "--allow-empty", "-m", "x")
    (other / "a.py").write_text("a\n")

    with pytest.raises(RoomGitError, match="room's folder"):
        asyncio.run(carry_edits(lane, other, REF))
    assert (other / "a.py").exists()


def test_the_copy_itself_is_refused_as_the_folder(room):
    _folder, lane = room

    with pytest.raises(RoomGitError, match="room's folder"):
        asyncio.run(carry_edits(lane, lane, REF))
