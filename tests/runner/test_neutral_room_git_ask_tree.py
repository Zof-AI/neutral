"""A read-only copy of a snapshot for answering a question, and removing it again."""

import asyncio
import os
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    ask_tree,
    drop_tree,
    register_neutral_room_routes,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def asks(tmp_path, monkeypatch):
    root = tmp_path / "asks"
    monkeypatch.setattr(neutral_room_git, "_ask_root", lambda: root)
    return root


@pytest.fixture
def repo(tmp_path, asks):
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-b", "main")
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "app.py").write_text("print('first')\n")
    os.symlink("/etc/hosts", work / "hosts-link")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    return work


def _snapshot(repo: Path, ref: str = "refs/neutral/room/claude") -> str:
    (repo / "app.py").write_text("print('snapshot')\n")
    _git(repo, "commit", "-am", "snapshot")
    commit = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", ref, commit)
    _git(repo, "reset", "--hard", "HEAD~1")
    return commit


def test_ask_tree_checks_out_snapshot_detached(repo, asks):
    commit = _snapshot(repo)
    branch_before = _git(repo, "symbolic-ref", "HEAD")

    for name in (commit, "refs/neutral/room/claude"):
        tree = Path(asyncio.run(ask_tree(repo, name))["path"])

        assert tree.is_relative_to(asks)
        assert (tree / "app.py").read_text() == "print('snapshot')\n"
        assert _git(tree, "rev-parse", "HEAD") == commit
        assert (
            subprocess.run(
                ["git", "symbolic-ref", "-q", "HEAD"], cwd=tree, capture_output=True
            ).returncode
            != 0
        )
    # The agent's own checkout and branch are untouched.
    assert (repo / "app.py").read_text() == "print('first')\n"
    assert _git(repo, "symbolic-ref", "HEAD") == branch_before


def test_ask_tree_symlink_reads_as_text(repo):
    commit = _snapshot(repo)

    tree = Path(asyncio.run(ask_tree(repo, commit))["path"])

    link = tree / "hosts-link"
    assert not link.is_symlink()
    assert link.read_text() == "/etc/hosts"


def test_drop_tree_only_removes_ask_trees(repo, asks, tmp_path):
    commit = _snapshot(repo)
    tree = Path(asyncio.run(ask_tree(repo, commit))["path"])
    keep = tmp_path / "keep"
    keep.mkdir()
    (asks / "ask-notours").mkdir()
    (asks / "ask-notours" / "tree").mkdir()

    for other in (
        str(repo),
        str(keep),
        str(asks),
        str(tree.parent),
        str(asks / "ask-notours" / "tree"),
        str(tree / ".." / ".." / ".." / "keep"),
        "relative/tree",
        "",
        "-rf",
        "bad\x00path",
    ):
        with pytest.raises(RoomGitError):
            asyncio.run(drop_tree(other))
    assert repo.is_dir() and keep.is_dir() and tree.is_dir()

    assert asyncio.run(drop_tree(str(tree))) == {"dropped": True}
    assert not tree.parent.exists()
    assert str(tree) not in _git(repo, "worktree", "list")
    # Dropping again is harmless.
    assert asyncio.run(drop_tree(str(tree))) == {"dropped": False}


def test_drop_tree_refuses_a_linked_ask_folder(repo, asks, tmp_path):
    victim = tmp_path / "victim"
    (victim / "tree").mkdir(parents=True)
    (victim / ".zof-ask-tree").write_text(str(repo))
    asks.mkdir(exist_ok=True)
    os.symlink(victim, asks / "ask-linked")

    with pytest.raises(RoomGitError):
        asyncio.run(drop_tree(str(asks / "ask-linked" / "tree")))
    assert (victim / "tree").is_dir()


@pytest.mark.parametrize(
    "commit",
    [
        "",
        "-x",
        "--output=/tmp/x",
        "HEAD",
        "main",
        "abc123",
        "A" * 40,
        "refs/heads/main",
        "refs/neutral/../heads/main",
        "refs/neutral/room/claude@{1}",
    ],
)
def test_ask_tree_refuses_a_bad_commit(repo, asks, commit):
    with pytest.raises(RoomGitError):
        asyncio.run(ask_tree(repo, commit))
    assert not asks.exists() or not any(asks.iterdir())


def test_ask_tree_refuses_an_unknown_commit(repo, asks):
    for commit in ("0" * 40, "refs/neutral/room/nobody"):
        with pytest.raises(RoomGitError, match="not in this repository"):
            asyncio.run(ask_tree(repo, commit))
    assert not asks.exists() or not any(asks.iterdir())


def test_ask_tree_outside_git_is_refused(tmp_path, asks):
    plain = tmp_path / "plain"
    plain.mkdir()
    with pytest.raises(RoomGitError):
        asyncio.run(ask_tree(plain, "0" * 40))


def test_ask_tree_cleans_up_when_git_fails(repo, asks, monkeypatch):
    commit = _snapshot(repo)
    real = neutral_room_git._git_sync

    def failing(args, cwd, **kwargs):
        if "worktree" in args and "add" in args:
            return neutral_room_git._Result(1, "", "boom")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", failing)
    with pytest.raises(RoomGitError):
        asyncio.run(ask_tree(repo, commit))
    assert not any(asks.iterdir())


def _client(workspace: str | None) -> TestClient:
    app = FastAPI()

    async def workspace_for(session_id: str) -> str | None:
        return workspace if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    return TestClient(app, raise_server_exceptions=False)


def test_the_runner_serves_ask_tree_and_drop_tree(repo):
    commit = _snapshot(repo)
    client = _client(str(repo))
    url = "/v1/sessions/s1/neutral/"

    made = client.post(url + "ask_tree", json={"commit": commit})
    assert made.status_code == 200
    path = made.json()["path"]
    assert (Path(path) / "app.py").is_file()

    assert client.post(url + "drop_tree", json={"path": path}).json() == {"dropped": True}
    assert client.post(url + "ask_tree", json={"commit": "-x"}).status_code == 409
    assert client.post(url + "ask_tree", json={"commit": 7}).status_code == 409
    assert client.post(url + "ask_tree", json={"commit": "0" * 40}).status_code == 409
    assert client.post(url + "drop_tree", json={"path": str(repo)}).status_code == 409
    assert client.post(url + "drop_tree", json={"path": ["x"]}).status_code == 409
    assert client.post(url + "drop_tree", content=b"nope").status_code == 409
    unknown = client.post("/v1/sessions/s2/neutral/ask_tree", json={"commit": commit})
    assert unknown.status_code == 409
    kept = client.post(url + "ask_tree", json={"commit": commit}).json()["path"]
    stranger = client.post("/v1/sessions/s2/neutral/drop_tree", json={"path": kept})
    assert stranger.status_code == 409
    assert Path(kept).is_dir()


def test_ask_tree_route_answers_409_for_a_link_loop_workspace(tmp_path, asks):
    loop = tmp_path / "loop"
    os.symlink(loop, loop)
    for workspace in (str(loop), "bad\x00path", str(tmp_path / "missing")):
        response = _client(workspace).post(
            "/v1/sessions/s1/neutral/ask_tree", json={"commit": "0" * 40}
        )
        assert response.status_code == 409
        assert response.json()["error"] == "room_git"


@pytest.mark.parametrize("error", [OSError("disk"), RuntimeError("loop"), ValueError("nul")])
def test_ask_routes_turn_unexpected_errors_into_409(repo, monkeypatch, error):
    def broken(*args, **kwargs):
        raise error

    monkeypatch.setattr(neutral_room_git, "_ask_tree_sync", broken)
    monkeypatch.setattr(neutral_room_git, "_drop_tree_sync", broken)
    client = _client(str(repo))
    url = "/v1/sessions/s1/neutral/"

    assert client.post(url + "ask_tree", json={"commit": "0" * 40}).status_code == 409
    assert client.post(url + "drop_tree", json={"path": "/x/tree"}).status_code == 409


def test_ask_root_refuses_a_linked_root(repo, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    root = tmp_path / "linked-asks"
    os.symlink(elsewhere, root)
    monkeypatch.setattr(neutral_room_git, "_ask_root", lambda: root)
    commit = _snapshot(repo)

    with pytest.raises(RoomGitError):
        asyncio.run(ask_tree(repo, commit))
    assert not any(elsewhere.iterdir())


def test_ask_routes_refuse_a_deeply_nested_body(repo):
    client = _client(str(repo))
    nested = b"[" * 100_000 + b"]" * 100_000

    for step in ("ask_tree", "drop_tree"):
        response = client.post(
            f"/v1/sessions/s1/neutral/{step}",
            content=nested,
            headers={"content-type": "application/json"},
        )
        assert response.status_code == 409
        assert response.json()["error"] == "room_git"


def test_drop_tree_refuses_a_root_it_does_not_own(repo, asks, monkeypatch):
    path = Path(asyncio.run(ask_tree(repo, _snapshot(repo)))["path"])
    real_getuid = os.getuid
    monkeypatch.setattr(os, "getuid", lambda: real_getuid() + 1)

    with pytest.raises(RoomGitError):
        asyncio.run(drop_tree(str(path)))
    assert path.is_dir()
