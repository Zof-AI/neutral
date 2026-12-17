"""Runner steps a hand-off needs: checkpoint, push and fetch a branch, branch from a snapshot."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    branch_from,
    checkpoint,
    fetch_branch,
    push_branch,
    register_neutral_room_routes,
    snapshot,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))

BRANCH = "neutral/room/claude"


@pytest.fixture(autouse=True)
def _local_origin(monkeypatch):
    # Test-only: these tests push to a bare repo on disk, which production refuses.
    monkeypatch.setattr(neutral_room_git, "_PROTOCOL_CONFIG", ("-c", "protocol.file.allow=always"))
    monkeypatch.setattr(neutral_room_git, "_remote_allowed", lambda url: True)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _init(path: Path) -> Path:
    _git(path, "config", "user.email", "dev@example.com")
    _git(path, "config", "user.name", "Dev")
    return path


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _init(work)
    (work / "checkout.py").write_text("def receipt(order):\n    return order\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "start")
    _git(work, "push", "-q", "origin", "main")
    return work


@pytest.fixture
def solo(tmp_path):
    work = tmp_path / "solo"
    _git(tmp_path, "init", "-q", "-b", "main", str(work))
    _init(work)
    (work / "a.txt").write_text("a\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "start")
    return work


def _agent_tree(repo: Path, name: str = "claude") -> Path:
    path = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", f"neutral/room/{name}", str(path))
    return path


def _origin(repo: Path) -> Path:
    return repo.parent / "origin.git"


def test_checkpoint_commits_untracked_and_modified(repo):
    tree = _agent_tree(repo)
    before = _git(tree, "rev-parse", "HEAD")
    (tree / "checkout.py").write_text("def receipt(order):\n    return [order]\n")
    (tree / "notes.md").write_text("open: refunds\n")

    result = asyncio.run(checkpoint(tree))

    assert result["created"] is True
    assert result["commit"] == _git(tree, "rev-parse", "HEAD")
    assert _git(tree, "rev-parse", "HEAD~1") == before
    assert _git(tree, "symbolic-ref", "HEAD") == f"refs/heads/{BRANCH}"
    assert _git(tree, "status", "--porcelain") == ""
    assert _git(tree, "show", "--name-only", "--format=", "HEAD").split() == [
        "checkout.py",
        "notes.md",
    ]
    assert _git(tree, "log", "-1", "--format=%an|%s") == "Zof Neutral|handoff checkpoint"


def test_checkpoint_noop_when_clean(repo):
    tree = _agent_tree(repo)
    head = _git(tree, "rev-parse", "HEAD")

    assert asyncio.run(checkpoint(tree)) == {"commit": head, "created": False}
    assert _git(tree, "rev-parse", "HEAD") == head


def test_checkpoint_runs_no_hooks_and_never_signs(repo):
    tree = _agent_tree(repo)
    marker = repo.parent / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\nexit 1\n")
    hook.chmod(0o755)
    _git(repo, "config", "commit.gpgsign", "true")
    (tree / "checkout.py").write_text("changed\n")

    assert asyncio.run(checkpoint(tree))["created"] is True
    assert not marker.exists()


def test_checkpoint_runs_no_fsmonitor(repo):
    tree = _agent_tree(repo)
    marker = repo.parent / "fsmonitor-ran"
    monitor = repo.parent / "monitor.sh"
    monitor.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\nexit 1\n")
    monitor.chmod(0o755)
    _git(repo, "config", "core.fsmonitor", str(monitor))
    (tree / "checkout.py").write_text("changed\n")

    assert asyncio.run(checkpoint(tree))["created"] is True
    assert not marker.exists()


def test_checkpoint_failure_raises(repo, monkeypatch):
    tree = _agent_tree(repo)
    (tree / "checkout.py").write_text("changed\n")
    real = neutral_room_git._git_sync

    def failing_commit(args, cwd, **kwargs):
        if "commit" in args:
            return neutral_room_git._Result(1, "", "fatal: cannot lock ref")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", failing_commit)

    with pytest.raises(RoomGitError, match="couldn't save"):
        asyncio.run(checkpoint(tree))
    # A failed checkpoint leaves nothing staged in the agent's copy.
    assert _git(tree, "diff", "--cached", "--name-only") == ""


def test_checkpoint_refuses_a_detached_head(repo):
    _git(repo, "checkout", "-q", "--detach")
    (repo / "checkout.py").write_text("changed\n")

    with pytest.raises(RoomGitError, match="not on a branch"):
        asyncio.run(checkpoint(repo))
    assert "checkout.py" in _git(repo, "status", "--porcelain")


@pytest.mark.parametrize("message", ["", "two\nlines", "x" * 201, "tab\there"])
def test_checkpoint_refuses_a_bad_message(repo, message):
    with pytest.raises(RoomGitError):
        asyncio.run(checkpoint(repo, message))


def test_checkpoint_without_a_workspace(tmp_path):
    with pytest.raises(RoomGitError):
        asyncio.run(checkpoint(tmp_path / "gone"))


def test_push_branch_no_prompt(repo, monkeypatch):
    tree = _agent_tree(repo)
    (tree / "checkout.py").write_text("changed\n")
    head = asyncio.run(checkpoint(tree))["commit"]
    pushes: list[tuple[list[str], dict[str, str]]] = []
    real = subprocess.run

    def spy(cmd, *args, **kwargs):
        if "push" in cmd:
            assert kwargs["stdin"] is subprocess.DEVNULL
            pushes.append((cmd[cmd.index("push") :], kwargs["env"]))
        return real(cmd, *args, **kwargs)

    monkeypatch.setattr(neutral_room_git.subprocess, "run", spy)

    assert asyncio.run(push_branch(tree, BRANCH)) == {"pushed": True, "reason": None}
    assert _git(_origin(repo), "rev-parse", f"refs/heads/{BRANCH}") == head
    [(args, env)] = pushes
    assert args == [
        "push",
        "--no-recurse-submodules",
        "origin",
        f"refs/heads/{BRANCH}:refs/heads/{BRANCH}",
    ]
    assert env["GIT_TERMINAL_PROMPT"] == "0"


def test_push_branch_without_a_remote(solo):
    _git(solo, "branch", BRANCH)
    assert asyncio.run(push_branch(solo, BRANCH)) == {"pushed": False, "reason": "no_remote"}


def test_push_branch_rejected_is_reported_not_raised(repo):
    _agent_tree(repo)
    hook = _origin(repo) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)

    assert asyncio.run(push_branch(repo, BRANCH)) == {"pushed": False, "reason": "rejected"}


def test_push_branch_never_forces_over_someone_elses_work(repo):
    tree = _agent_tree(repo)
    assert asyncio.run(push_branch(tree, BRANCH))["pushed"] is True
    other = repo.parent / "other"
    _git(repo.parent, "clone", "-q", "-b", BRANCH, str(_origin(repo)), str(other))
    _init(other)
    (other / "theirs.txt").write_text("theirs\n")
    _git(other, "add", ".")
    _git(other, "commit", "-q", "-m", "theirs")
    _git(other, "push", "-q", "origin", BRANCH)
    theirs = _git(other, "rev-parse", "HEAD")
    (tree / "checkout.py").write_text("mine\n")
    asyncio.run(checkpoint(tree))

    assert asyncio.run(push_branch(tree, BRANCH)) == {"pushed": False, "reason": "rejected"}
    assert _git(_origin(repo), "rev-parse", f"refs/heads/{BRANCH}") == theirs


def test_push_branch_unreachable_remote_is_an_error(repo):
    _agent_tree(repo)
    _git(repo, "remote", "set-url", "origin", str(repo.parent / "missing.git"))

    assert asyncio.run(push_branch(repo, BRANCH)) == {"pushed": False, "reason": "error"}


@pytest.mark.parametrize(
    "branch",
    ["main", "refs/heads/main", "neutral/../main", "neutral-wip/room/claude", "-f", "neutral/"],
)
def test_push_branch_refuses_branches_outside_the_room(repo, branch):
    with pytest.raises(RoomGitError):
        asyncio.run(push_branch(repo, branch))


def test_push_branch_refuses_a_branch_that_does_not_exist(repo):
    with pytest.raises(RoomGitError, match="no branch"):
        asyncio.run(push_branch(repo, "neutral/room/nobody"))


def test_fetch_branch_creates_local(repo, tmp_path):
    tree = _agent_tree(repo)
    (tree / "checkout.py").write_text("changed\n")
    pushed = asyncio.run(checkpoint(tree))["commit"]
    asyncio.run(push_branch(tree, BRANCH))
    elsewhere = tmp_path / "elsewhere"
    _git(tmp_path, "clone", "-q", str(_origin(repo)), str(elsewhere))

    assert asyncio.run(fetch_branch(elsewhere, BRANCH)) == {
        "fetched": True,
        "commit": pushed,
        "reason": None,
    }
    assert _git(elsewhere, "rev-parse", f"refs/heads/{BRANCH}") == pushed
    assert _git(elsewhere, "symbolic-ref", "HEAD") == "refs/heads/main"


def test_fetch_branch_refuses_a_checked_out_branch(repo):
    tree = _agent_tree(repo)
    head = _git(tree, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="in use"):
        asyncio.run(fetch_branch(repo, BRANCH))
    assert _git(tree, "rev-parse", "HEAD") == head


def test_fetch_branch_without_a_remote(solo):
    assert asyncio.run(fetch_branch(solo, BRANCH)) == {
        "fetched": False,
        "commit": None,
        "reason": "no_remote",
    }


def test_fetch_branch_missing_on_the_remote_is_an_error(repo):
    assert asyncio.run(fetch_branch(repo, "neutral/room/nobody")) == {
        "fetched": False,
        "commit": None,
        "reason": "error",
    }


@pytest.mark.parametrize("branch", ["main", "neutral/../main", "+neutral/x", "neutral/a b"])
def test_fetch_branch_refuses_branches_outside_the_room(repo, branch):
    with pytest.raises(RoomGitError):
        asyncio.run(fetch_branch(repo, branch))


def test_branch_from_snapshot_leaves_worktree_alone(repo):
    tree = _agent_tree(repo)
    (tree / "checkout.py").write_text("work in progress\n")
    snap = asyncio.run(snapshot(tree, "refs/neutral/room/claude"))["commit"]
    head, status = _git(tree, "rev-parse", "HEAD"), _git(tree, "status", "--porcelain")
    main_head = _git(repo, "rev-parse", "HEAD")

    result = asyncio.run(branch_from(repo, snap, "neutral/room/codex"))

    assert result == {"branch": "neutral/room/codex", "commit": snap, "created": True}
    assert _git(repo, "rev-parse", "refs/heads/neutral/room/codex") == snap
    assert _git(tree, "rev-parse", "HEAD") == head
    assert _git(tree, "status", "--porcelain") == status
    assert _git(repo, "rev-parse", "HEAD") == main_head
    assert _git(repo, "status", "--porcelain") == ""


def test_branch_from_is_idempotent(repo):
    head = _git(repo, "rev-parse", "HEAD")
    first = asyncio.run(branch_from(repo, head, "neutral/room/codex"))
    again = asyncio.run(branch_from(repo, head, "neutral/room/codex"))

    assert first["created"] is True
    assert again == {"branch": "neutral/room/codex", "commit": head, "created": False}


def test_branch_from_refuses_an_existing_branch_elsewhere(repo):
    tree = _agent_tree(repo)
    (tree / "checkout.py").write_text("changed\n")
    moved = asyncio.run(checkpoint(tree))["commit"]
    head = _git(repo, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="already exists"):
        asyncio.run(branch_from(repo, head, BRANCH))
    assert _git(repo, "rev-parse", f"refs/heads/{BRANCH}") == moved


def test_branch_from_refuses_an_unknown_commit(repo):
    with pytest.raises(RoomGitError, match="not in this repository"):
        asyncio.run(branch_from(repo, "1" * 40, "neutral/room/codex"))


@pytest.mark.parametrize(
    ("commit", "branch"),
    [("HEAD", "neutral/room/codex"), (None, "main"), (None, "neutral/../main")],
)
def test_branch_from_refuses_bad_input(repo, commit, branch):
    with pytest.raises(RoomGitError):
        asyncio.run(branch_from(repo, commit or _git(repo, "rev-parse", "HEAD"), branch))


def test_the_runner_serves_the_handoff_steps(repo, tmp_path):
    app = FastAPI()
    tree = _agent_tree(repo)
    elsewhere = tmp_path / "elsewhere"
    _git(tmp_path, "clone", "-q", str(_origin(repo)), str(elsewhere))
    spaces = {"s1": tree, "s2": elsewhere}

    async def workspace_for(session_id):
        found = spaces.get(session_id)
        return str(found) if found else None

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app)
    base = "/v1/sessions/{}/neutral/{}"

    (tree / "checkout.py").write_text("changed\n")
    saved = client.post(base.format("s1", "checkpoint"), json={})
    assert saved.status_code == 200 and saved.json()["created"] is True
    bad = client.post(base.format("s1", "checkpoint"), json={"message": "a\nb"})
    assert bad.status_code == 409
    assert client.post(base.format("s1", "checkpoint"), json={"message": 3}).status_code == 409

    pushed = client.post(base.format("s1", "push_branch"), json={"branch": BRANCH})
    assert pushed.json() == {"pushed": True, "reason": None}
    assert (
        client.post(base.format("s1", "push_branch"), json={"branch": "main"}).status_code == 409
    )

    fetched = client.post(base.format("s2", "fetch_branch"), json={"branch": BRANCH})
    assert fetched.json()["commit"] == saved.json()["commit"]
    assert client.post(base.format("s2", "fetch_branch"), json={}).status_code == 409

    made = client.post(
        base.format("s2", "branch_from"),
        json={"commit": saved.json()["commit"], "branch": "neutral/room/codex"},
    )
    assert made.json()["created"] is True
    assert client.post(base.format("s2", "branch_from"), json={"commit": 1}).status_code == 409
    assert client.post(base.format("s3", "checkpoint"), json={}).status_code == 409
