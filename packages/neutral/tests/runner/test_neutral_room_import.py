"""Bring-in: a person's own folder is copied into the room's repository, and left as it was."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner.neutral_room_git import (
    ROOMS_ON_HEADER,
    RoomGitError,
    register_neutral_room_routes,
)
from zof_neutral.runner.neutral_room_import import import_folder
from zof_neutral.server.feature_flags import FeatureFlags

REF = "refs/neutral/room1/import-abc123"
BRANCH = "neutral/room1/claude-2-abc123"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    return path.resolve()


@pytest.fixture
def room(tmp_path):
    """The room folder, and the person's own worktree of it on their branch, with edits."""
    folder = _repo(tmp_path / "room")
    (folder / "app.py").write_text("print('v1')\n")
    (folder / ".gitignore").write_text(".env\n")
    _git(folder, "add", ".")
    _git(folder, "commit", "-q", "-m", "base")
    mine = tmp_path / "mine"
    _git(folder, "worktree", "add", "-q", "-b", "retry-change", str(mine))
    (mine / "app.py").write_text("print('v2')\n")
    _git(mine, "commit", "-q", "-am", "committed work")
    (mine / "app.py").write_text("print('v3')\n")
    (mine / "staged.py").write_text("staged\n")
    _git(mine, "add", "staged.py")
    (mine / "new.py").write_text("one\ntwo\n")
    (mine / ".env").write_text("TOKEN=never-copied\n")
    return folder, mine.resolve()


def _has_ref(folder: Path) -> bool:
    found = ["git", "rev-parse", "--verify", "-q", REF]
    return subprocess.run(found, cwd=folder, capture_output=True).returncode == 0


def _state(path: Path) -> tuple[str, str, str, str]:
    return (
        _git(path, "rev-parse", "HEAD"),
        _git(path, "rev-parse", "--abbrev-ref", "HEAD"),
        _git(path, "status", "--porcelain", "--untracked-files=all"),
        _git(path, "diff", "--cached", "--name-only"),
    )


def test_copies_committed_staged_and_untracked_work_and_leaves_the_folder_as_it_was(room):
    folder, mine = room
    before = _state(mine)

    result = asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))

    assert result["same_repo"] is True
    assert result["branch"] == "retry-change"
    assert _state(mine) == before
    assert (mine / "new.py").exists() and (mine / ".env").exists()
    commit = result["commit"]
    assert _git(folder, "rev-parse", REF) == commit
    assert _git(folder, "rev-parse", f"refs/heads/{BRANCH}") == commit
    assert _git(folder, "rev-parse", f"{commit}^") == _git(mine, "rev-parse", "HEAD")
    assert _git(folder, "show", f"{commit}:app.py") == "print('v3')"
    assert _git(folder, "show", f"{commit}:staged.py") == "staged"
    assert _git(folder, "show", f"{commit}:new.py") == "one\ntwo"


def test_ignored_files_such_as_env_files_are_never_copied(room):
    folder, mine = room

    result = asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))

    listed = _git(folder, "ls-tree", "-r", "--name-only", result["commit"])
    assert ".env" not in listed.splitlines()


def test_a_clean_folder_brings_its_own_commit(room):
    folder, mine = room
    _git(mine, "add", "-A")
    _git(mine, "commit", "-q", "-m", "all")
    head = _git(mine, "rev-parse", "HEAD")

    result = asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))

    assert result["commit"] == head


def test_check_reports_the_files_since_the_room_branch_and_stores_nothing(room):
    folder, mine = room
    objects = _git(folder, "count-objects")

    result = asyncio.run(import_folder(folder, mine, folder))

    assert result["same_repo"] is True and "commit" not in result
    files = {item["path"]: item for item in result["files"]}
    assert files["new.py"] == {"path": "new.py", "added": 2, "removed": 0}
    assert set(files) == {"app.py", "new.py", "staged.py"}
    assert _git(folder, "count-objects") == objects
    assert not _has_ref(folder)


def test_a_folder_of_another_repository_is_not_the_same_repo_and_nothing_is_written(
    room, tmp_path
):
    folder, _mine = room
    other = _repo(tmp_path / "other")
    _git(other, "commit", "-q", "--allow-empty", "-m", "x")
    (other / "a.py").write_text("a\n")

    assert asyncio.run(import_folder(folder, other, folder, REF, BRANCH)) == {"same_repo": False}
    assert (other / "a.py").exists()
    assert not _has_ref(folder)


def test_a_folder_that_is_not_a_repository_is_not_the_same_repo(room, tmp_path):
    folder, _mine = room
    plain = tmp_path / "plain"
    plain.mkdir()

    assert asyncio.run(import_folder(folder, plain, folder, REF, BRANCH)) == {"same_repo": False}
    assert asyncio.run(import_folder(folder, tmp_path / "gone", folder, REF, BRANCH)) == {
        "same_repo": False
    }


def test_a_subfolder_of_the_persons_worktree_brings_the_whole_worktree(room):
    folder, mine = room
    (mine / "pkg").mkdir()
    (mine / "pkg" / "x.py").write_text("x\n")

    result = asyncio.run(import_folder(folder, mine / "pkg", folder, REF, BRANCH))

    assert _git(folder, "show", f"{result['commit']}:new.py") == "one\ntwo"


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/neutral/../heads/main", ""])
def test_a_ref_outside_neutral_is_refused(room, ref):
    folder, mine = room

    with pytest.raises(RoomGitError, match="Invalid snapshot name"):
        asyncio.run(import_folder(folder, mine, folder, ref, BRANCH))


def _client(workspace: Path) -> TestClient:
    app = FastAPI()

    async def workspace_for(session_id: str) -> str | None:
        return str(workspace)

    register_neutral_room_routes(app, workspace_for, features=FeatureFlags())
    return TestClient(app, raise_server_exceptions=False)


def test_route_is_behind_room_collaboration(room):
    folder, mine = room

    off = _client(folder).post(
        "/v1/sessions/s1/neutral/import_folder",
        json={"folder": str(mine), "room_folder": str(folder), "ref": REF, "branch": BRANCH},
    )
    assert off.status_code == 409

    on = _client(folder).post(
        "/v1/sessions/s1/neutral/import_folder",
        json={"folder": str(mine), "room_folder": str(folder), "ref": REF, "branch": BRANCH},
        headers={ROOMS_ON_HEADER: "on"},
    )
    assert on.status_code == 200 and on.json()["same_repo"] is True


def test_route_refuses_a_missing_folder(room):
    folder, _mine = room

    answer = _client(folder).post(
        "/v1/sessions/s1/neutral/import_folder",
        json={"ref": REF},
        headers={ROOMS_ON_HEADER: "on"},
    )
    assert answer.status_code == 409 and answer.json()["error"] == "room_git"


def test_a_retry_keeps_the_branch_it_made(room):
    folder, mine = room
    # Committed, so both copies are the same commit whatever the clock says.
    _git(mine, "add", "-A")
    _git(mine, "commit", "-q", "-m", "all")

    first = asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))
    again = asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))

    assert first["commit"] == again["commit"]


def test_a_branch_taken_by_other_work_is_refused(room):
    folder, mine = room
    _git(folder, "branch", BRANCH)

    with pytest.raises(RoomGitError, match="already exists"):
        asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))


def test_only_the_rooms_own_folder_takes_the_work(room, tmp_path):
    folder, mine = room

    with pytest.raises(RoomGitError, match="room's folder"):
        asyncio.run(import_folder(folder, mine, mine, REF, BRANCH))


def test_a_ref_without_a_branch_is_refused(room):
    folder, mine = room

    with pytest.raises(RoomGitError, match="Invalid snapshot name"):
        asyncio.run(import_folder(folder, mine, folder, REF, None))
