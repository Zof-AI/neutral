"""Combining agents' work onto the room folder on its own computer, for a Land without Zof."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    combine_local,
    land,
    room_folder,
    snapshot,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
APP = "one\ntwo\nthree\nfour\nfive\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def room(tmp_path):
    """A created room folder with no remote, and two agents' own copies of it."""
    plain = tmp_path / "plain"
    plain.mkdir()
    folder = Path(asyncio.run(room_folder(plain, "r1"))["folder"])
    _git(folder, "config", "user.email", "dev@example.com")
    _git(folder, "config", "user.name", "Dev")
    (folder / "app.py").write_text(APP)
    _git(folder, "add", ".")
    _git(folder, "commit", "-m", "start")
    copies = {}
    for key in ("codex", "claude"):
        copies[key] = tmp_path / key
        _git(folder, "worktree", "add", "-b", f"neutral/r1/{key}", str(copies[key]))
    return plain, folder, copies


def _snaps(copies):
    return {
        key: asyncio.run(snapshot(copy, f"refs/neutral/r1/{key}"))["commit"]
        for key, copy in copies.items()
    }


def _combine(room):
    plain, folder, copies = room
    return asyncio.run(combine_local(plain, folder, _snaps(copies)))


def test_clean_work_combines_without_touching_the_folder_then_lands(room):
    plain, folder, copies = room
    head = _git(folder, "rev-parse", "HEAD")
    (copies["codex"] / "app.py").write_text(APP.replace("one", "ONE"))
    (copies["claude"] / "new.txt").write_text("a\nb\n")
    found = _combine(room)
    assert found["checked"] is True and found["github"] is False
    assert (found["head"], found["branch"]) == (head, "main")
    assert found["agents"] == {
        "codex": {"files": 1, "added": 1, "removed": 1},
        "claude": {"files": 1, "added": 2, "removed": 0},
    }
    assert found["total"] == {"files": 2, "added": 3, "removed": 1}
    assert _git(folder, "rev-parse", "HEAD") == head
    assert _git(folder, "status", "--porcelain") == ""
    # The same files give the same tree, though the commits differ.
    assert _combine(room)["tree"] == found["tree"]

    asyncio.run(land(plain, folder, found["commit"], head))
    assert (folder / "app.py").read_text() == APP.replace("one", "ONE")
    assert (folder / "new.txt").read_text() == "a\nb\n"
    # All of it landed, so there is nothing left to land.
    again = _combine(room)
    assert (again["checked"], again["agents"], again["commit"]) == (True, {}, None)


def test_agents_that_changed_the_same_lines_are_named_with_the_lines(room):
    _, _, copies = room
    (copies["codex"] / "app.py").write_text(APP.replace("three", "codex"))
    (copies["claude"] / "app.py").write_text(APP.replace("three", "claude"))
    found = _combine(room)
    assert found["commit"] is None and found["behind"] == []
    assert found["pairs"] == [
        {"a": "codex", "b": "claude", "paths": [{"path": "app.py", "lines": [3, 3]}]}
    ]


def test_work_that_conflicts_with_the_folder_names_the_agent(room):
    _, folder, copies = room
    (copies["codex"] / "app.py").write_text(APP.replace("two", "codex"))
    (folder / "app.py").write_text(APP.replace("two", "landed"))
    _git(folder, "commit", "-am", "landed")
    found = _combine(room)
    assert found["commit"] is None and found["pairs"] == []
    assert found["behind"] == [{"key": "codex", "paths": [{"path": "app.py", "lines": [2, 2]}]}]


def test_a_folder_with_its_own_changes_is_refused(room):
    _, folder, _ = room
    (folder / "stray.txt").write_text("x")
    with pytest.raises(RoomGitError, match="uncommitted changes no agent in the room made"):
        _combine(room)


@pytest.mark.parametrize(
    "junk",
    ["__pycache__/app.cpython-313.pyc", "pkg/__pycache__/m.pyc", ".pytest_cache/v", ".DS_Store"],
)
def test_cache_files_neither_block_land_nor_count_as_work(room, junk):
    plain, folder, copies = room
    for where in (folder, copies["codex"]):
        (where / junk).parent.mkdir(parents=True, exist_ok=True)
        (where / junk).write_bytes(b"cache")
    (copies["codex"] / "app.py").write_text(APP.replace("one", "ONE"))
    found = _combine(room)
    assert found["agents"] == {"codex": {"files": 1, "added": 1, "removed": 1}}
    head = found["head"]
    asyncio.run(land(plain, folder, found["commit"], head))
    assert junk not in _git(folder, "ls-files")


@pytest.mark.parametrize(
    ("url", "github"),
    [
        ("https://github.com/example/payments-demo.git", True),
        ("git@github.com:example/payments-demo.git", True),
        ("ssh://git@ssh.github.com/example/payments-demo.git", True),
        # An SSH alias may be GitHub, and nothing here can tell.
        ("git@github-work:example/payments-demo.git", True),
        ("short:example/payments-demo.git", True),
        ("https://git.example.com/example/payments-demo.git", False),
    ],
)
def test_it_says_whether_the_folder_is_on_github(room, url, github):
    _git(room[1], "config", "url.https://github.com/.insteadOf", "short:")
    _git(room[1], "remote", "add", "upstream", url)
    assert _combine(room)["github"] is github


@pytest.mark.parametrize("commits", [{"../x": "a" * 40}, {"codex": "HEAD"}, {"codex": "a" * 40}])
def test_names_and_commits_it_cant_trust_are_refused(room, commits):
    plain, folder, _ = room
    with pytest.raises(RoomGitError):
        asyncio.run(combine_local(plain, folder, commits))


def test_the_runner_serves_it_only_for_the_rooms_own_folder(room, tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    plain, folder, copies = room
    body = {"folder": str(folder), "commits": _snaps(copies)}

    async def workspace_for(session_id):
        return str(plain)

    def client(**kwargs):
        app = FastAPI()
        register_neutral_room_routes(app, workspace_for, **kwargs)
        return TestClient(app)

    url = "/v1/sessions/s1/neutral/combine_local"
    on = client(features=ROOM_ON)
    assert on.post(url, json=body).json()["checked"] is True
    for bad in ({**body, "folder": str(copies["codex"])}, {**body, "commits": ["x"]}, {}):
        assert on.post(url, json=bad).status_code == 409
    assert client(features=FeatureFlags(frozenset())).post(url, json=body).status_code == 409
