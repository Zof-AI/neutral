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
from zof_neutral.runner.neutral_room_import import drop_import, import_folder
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


def _bring(folder: Path, mine: Path) -> dict:
    """Preview, then copy exactly what the preview saw, as the server does."""

    async def both() -> dict:
        seen = await import_folder(folder, mine, folder)
        return await import_folder(folder, mine, folder, REF, BRANCH, tree=seen["tree"])

    return asyncio.run(both())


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

    result = _bring(folder, mine)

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

    result = _bring(folder, mine)

    listed = _git(folder, "ls-tree", "-r", "--name-only", result["commit"])
    assert ".env" not in listed.splitlines()


def test_a_clean_folder_brings_its_own_commit(room):
    folder, mine = room
    _git(mine, "add", "-A")
    _git(mine, "commit", "-q", "-m", "all")
    head = _git(mine, "rev-parse", "HEAD")

    result = _bring(folder, mine)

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

    result = _bring(folder, mine / "pkg")

    assert _git(folder, "show", f"{result['commit']}:new.py") == "one\ntwo"


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/neutral/../heads/main", ""])
def test_a_ref_outside_neutral_is_refused(room, ref):
    folder, mine = room

    with pytest.raises(RoomGitError, match="Invalid snapshot name"):
        asyncio.run(import_folder(folder, mine, folder, ref, BRANCH, tree="0" * 40))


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
        json={"folder": str(mine), "room_folder": str(folder)},
    )
    assert off.status_code == 409

    on = _client(folder).post(
        "/v1/sessions/s1/neutral/import_folder",
        json={"folder": str(mine), "room_folder": str(folder)},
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

    first = _bring(folder, mine)
    again = _bring(folder, mine)

    assert first["commit"] == again["commit"]


def test_a_branch_taken_by_other_work_is_refused(room):
    folder, mine = room
    _git(folder, "branch", BRANCH)

    with pytest.raises(RoomGitError, match="already exists"):
        (_bring(folder, mine))


def test_only_the_rooms_own_folder_takes_the_work(room, tmp_path):
    folder, mine = room

    with pytest.raises(RoomGitError, match="room's folder"):
        asyncio.run(import_folder(folder, mine, mine, REF, BRANCH, tree="0" * 40))


def test_a_ref_without_a_branch_is_refused(room):
    folder, mine = room

    with pytest.raises(RoomGitError, match="Invalid snapshot name"):
        asyncio.run(import_folder(folder, mine, folder, REF, None))


SECRETS = [
    ".env",
    "api/.env.production",
    "deploy/server.pem",
    "deploy/tls.key",
    "certs/client.p12",
    "id_rsa",
    ".ssh/id_ed25519",
    "credentials.json",
    ".aws/credentials",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".docker/config.json",
    ".git-credentials",
    "infra/terraform.tfstate",
]


@pytest.fixture
def bare(tmp_path):
    """A room whose repository has no .gitignore, and a worktree full of secret-looking files."""
    folder = _repo(tmp_path / "bare-room")
    (folder / "app.py").write_text("v1\n")
    _git(folder, "add", ".")
    _git(folder, "commit", "-q", "-m", "base")
    mine = tmp_path / "bare-mine"
    _git(folder, "worktree", "add", "-q", "-b", "mine", str(mine))
    (mine / "app.py").write_text("v2\n")
    for name in SECRETS:
        (mine / name).parent.mkdir(parents=True, exist_ok=True)
        (mine / name).write_text("SECRET=1\n")
    return folder, mine.resolve()


def test_secret_looking_files_are_never_copied_even_without_a_gitignore(bare):
    folder, mine = bare

    result = _bring(folder, mine)

    listed = _git(folder, "ls-tree", "-r", "--name-only", result["commit"]).splitlines()
    assert sorted(listed) == ["app.py"]
    assert sorted(result["withheld"]) == sorted(SECRETS)
    assert all((mine / name).exists() for name in SECRETS)


def test_the_preview_lists_what_looks_like_secrets(bare):
    folder, mine = bare

    seen = asyncio.run(import_folder(folder, mine, folder))

    assert sorted(seen["withheld"]) == sorted(SECRETS)
    assert [item["path"] for item in seen["files"]] == ["app.py"]
    assert len(seen["tree"]) == 40


def test_a_file_made_after_the_preview_is_not_copied_and_start_says_so(room):
    folder, mine = room

    async def scenario() -> tuple[dict, dict]:
        seen = await import_folder(folder, mine, folder)
        (mine / "late.py").write_text("late\n")
        return seen, await import_folder(folder, mine, folder, REF, BRANCH, tree=seen["tree"])

    seen, changed = asyncio.run(scenario())

    assert changed["changed"] is True and "commit" not in changed
    assert changed["tree"] != seen["tree"]
    assert "late.py" in [item["path"] for item in changed["files"]]
    assert not _has_ref(folder)
    assert (
        subprocess.run(
            ["git", "rev-parse", "--verify", "-q", f"refs/heads/{BRANCH}"],
            cwd=folder,
            capture_output=True,
        ).returncode
        != 0
    )


def test_a_copy_without_the_previewed_tree_is_refused(room):
    folder, mine = room

    with pytest.raises(RoomGitError, match="Review"):
        asyncio.run(import_folder(folder, mine, folder, REF, BRANCH))


def test_drop_takes_back_the_ref_and_branch_it_made(room):
    folder, mine = room
    made = _bring(folder, mine)

    asyncio.run(drop_import(folder, folder, REF, BRANCH, made["commit"]))

    assert not _has_ref(folder)
    branches = _git(folder, "branch", "--list", BRANCH)
    assert branches == ""


def test_drop_leaves_a_branch_that_moved_on(room):
    folder, mine = room
    made = _bring(folder, mine)
    _git(folder, "update-ref", f"refs/heads/{BRANCH}", _git(folder, "rev-parse", "main"))

    asyncio.run(drop_import(folder, folder, REF, BRANCH, made["commit"]))

    assert _git(folder, "branch", "--list", BRANCH).strip() == BRANCH
