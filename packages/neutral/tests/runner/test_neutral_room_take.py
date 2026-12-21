"""Take: one secret-free commit of the room's work, as a bundle a person's own checkout reads."""

import asyncio
import base64
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner.neutral_room_git import RoomGitError
from zof_neutral.runner.neutral_room_take import take_work


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(folder: Path, message: str) -> str:
    _git(folder, "add", "-A")
    _git(folder, "commit", "-q", "-m", message)
    return _git(folder, "rev-parse", "HEAD")


@pytest.fixture
def repos(tmp_path):
    """The room's folder with an agent's worktree, and a person's own clone of the same repo."""
    room = tmp_path / "room"
    room.mkdir()
    _git(room, "init", "-q", "-b", "main")
    _git(room, "config", "user.email", "dev@example.com")
    _git(room, "config", "user.name", "Dev")
    (room / "app.py").write_text("v1\n")
    (room / "old.py").write_text("gone\n")
    _commit(room, "base")
    home = tmp_path / "home"
    _git(tmp_path, "clone", "-q", str(room), str(home))
    lane = tmp_path / "lane"
    _git(room, "worktree", "add", "-q", "-b", "neutral/r1/a", str(lane))
    return room.resolve(), lane.resolve(), home.resolve()


def _have(home: Path) -> list[str]:
    return [_git(home, "rev-parse", "HEAD")]


def _unbundle(home: Path, result: dict, tmp_path: Path) -> None:
    path = tmp_path / "take.bundle"
    path.write_bytes(base64.b64decode(result["bundle"]))
    _git(home, "bundle", "verify", "-q", str(path))
    _git(home, "bundle", "unbundle", str(path))


def test_an_agents_work_comes_as_one_commit_on_what_the_person_has(repos, tmp_path):
    room, lane, home = repos
    (lane / "app.py").write_text("v2\n")
    (lane / "old.py").unlink()
    (lane / "new.py").write_text("x\n")
    _commit(lane, "turn 1")
    (lane / "new.py").write_text("x = 2\n")
    tip = _commit(lane, "turn 2")

    result = asyncio.run(take_work(lane, _have(home), commit=tip, message="From the room"))

    assert result["base"] == _have(home)[0]
    assert {(f["path"], f["status"]) for f in result["files"]} == {
        ("app.py", "modified"),
        ("old.py", "deleted"),
        ("new.py", "added"),
    }
    _unbundle(home, result, tmp_path)
    commit = result["commit"]
    assert _git(home, "rev-parse", f"{commit}^") == result["base"]
    assert _git(home, "show", f"{commit}:new.py") == "x = 2"
    assert _git(home, "log", "-1", "--format=%s", commit) == "From the room"
    # Nothing in the room's repository points at the commit afterwards.
    assert _git(room, "for-each-ref", "refs/neutral/take/") == ""


def test_secret_looking_files_stay_out_of_the_commit_and_the_bundle(repos, tmp_path):
    _room, lane, home = repos
    (lane / "app.py").write_text("v2\n")
    (lane / ".env").write_text("TOKEN=not-real\n")
    (lane / "deploy").mkdir()
    (lane / "deploy" / "server.pem").write_text("not a real key\n")
    tip = _commit(lane, "turn with secrets")

    result = asyncio.run(take_work(lane, _have(home), commit=tip))

    assert result["withheld"] == [".env", "deploy/server.pem"]
    assert [f["path"] for f in result["files"]] == ["app.py"]
    _unbundle(home, result, tmp_path)
    names = _git(home, "ls-tree", "-r", "--name-only", result["commit"]).split()
    assert ".env" not in names and "deploy/server.pem" not in names
    # The bundle holds no blob with the secret either.
    secret = _git(lane, "rev-parse", f"{tip}:.env")
    gone = subprocess.run(["git", "cat-file", "-e", secret], cwd=home, check=False)
    assert gone.returncode != 0


def test_landed_work_is_taken_from_the_room_folder(repos, tmp_path):
    room, _, home = repos
    (room / "app.py").write_text("landed\n")
    _commit(room, "Land the room's work")

    result = asyncio.run(take_work(room, _have(home), folder=str(room)))

    _unbundle(home, result, tmp_path)
    assert _git(home, "show", f"{result['commit']}:app.py") == "landed"


def test_the_nearest_commit_the_person_has_is_the_base(repos, tmp_path):
    room, lane, home = repos
    (room / "app.py").write_text("landed\n")
    landed = _commit(room, "landed")
    _git(home, "pull", "-q")
    _git(lane, "merge", "-q", "--ff-only", "main")
    (lane / "new.py").write_text("x\n")
    tip = _commit(lane, "turn")

    old = _git(home, "rev-parse", "HEAD~1")
    result = asyncio.run(take_work(lane, [old, _have(home)[0]], commit=tip))

    assert result["base"] == landed
    assert [f["path"] for f in result["files"]] == ["new.py"]


def test_nothing_new_when_the_folder_already_has_the_work(repos):
    _, lane, home = repos

    result = asyncio.run(take_work(lane, _have(home), commit=_git(lane, "rev-parse", "HEAD")))

    assert result["commit"] is None and "bundle" not in result


def test_a_folder_of_another_repository_is_refused(repos, tmp_path):
    _, lane, _ = repos
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q", "-b", "main")
    _git(
        other,
        "-c",
        "user.name=O",
        "-c",
        "user.email=o@example.com",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    tip = _git(lane, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="doesn't share history"):
        asyncio.run(take_work(lane, [_git(other, "rev-parse", "HEAD")], commit=tip))


@pytest.mark.parametrize(
    "have",
    [[], ["nope"], ["a" * 40] * 65, "a" * 40, [1]],
)
def test_bad_have_lists_are_refused(repos, have):
    _, lane, _ = repos

    with pytest.raises(RoomGitError, match="Invalid list"):
        asyncio.run(take_work(lane, have, commit=_git(lane, "rev-parse", "HEAD")))


def test_a_folder_outside_the_room_is_refused(repos, tmp_path):
    room, _, home = repos

    with pytest.raises(RoomGitError, match="room's folder"):
        asyncio.run(take_work(room, _have(home), folder=str(home)))


def test_an_unknown_commit_is_refused(repos):
    _, lane, home = repos

    with pytest.raises(RoomGitError, match="isn't in the repository"):
        asyncio.run(take_work(lane, _have(home), commit="b" * 40))
