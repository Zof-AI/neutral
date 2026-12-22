"""Snapshot, per-turn diff and combine for the agents' worktrees in one room."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    changed_paths,
    combine,
    diff,
    local_trial_merge,
    merge_base,
    publish,
    push_combined,
    room_folder,
    snapshot,
    trial_merge,
)


@pytest.fixture(autouse=True)
def _local_origin(monkeypatch):
    # Test-only: these tests push to a bare repo on disk, which production refuses.
    monkeypatch.setattr(neutral_room_git, "_PROTOCOL_CONFIG", ("-c", "protocol.file.allow=always"))
    monkeypatch.setattr(neutral_room_git, "_remote_allowed", lambda url: True)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", str(origin), str(work))
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "payments").mkdir()
    (work / "payments" / "retry.py").write_text("def charge(order):\n    return bank(order)\n")
    (work / "checkout.py").write_text("def receipt(order):\n    return order\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    _git(work, "push", "origin", "main")
    return work


def _worktree(repo: Path, name: str) -> Path:
    path = repo.parent / name
    _git(repo, "worktree", "add", "-b", f"neutral/room/{name}", str(path))
    return path


def test_snapshot_records_uncommitted_and_untracked_files_without_touching_the_worktree(repo):
    claude = _worktree(repo, "claude")
    (claude / "payments" / "retry.py").write_text(
        "def charge(order):\n    key = order.payment_id\n    return bank(order, key)\n"
    )
    (claude / "payments" / "keys.py").write_text("KEY = 1\n")
    status_before = _git(claude, "status", "--porcelain")
    head = _git(claude, "rev-parse", "HEAD")

    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))

    assert snap["head"] == head and snap["commit"] != head
    assert _git(claude, "status", "--porcelain") == status_before
    assert _git(claude, "rev-parse", "HEAD") == head
    assert _git(repo, "rev-parse", "refs/neutral/room/claude") == snap["commit"]
    files = asyncio.run(diff(claude, asyncio.run(merge_base(claude)), snap["commit"]))
    by_path = {file["path"]: file for file in files}
    assert by_path["payments/retry.py"]["status"] == "modified"
    assert (by_path["payments/retry.py"]["added"], by_path["payments/retry.py"]["removed"]) == (
        2,
        1,
    )
    assert "+    key = order.payment_id" in by_path["payments/retry.py"]["patch"]
    assert by_path["payments/keys.py"]["status"] == "added"


def test_an_unchanged_tree_snapshots_as_its_head(repo):
    snap = asyncio.run(snapshot(repo, "refs/neutral/room/codex"))
    assert snap["commit"] == snap["head"]


def test_combine_merges_both_agents_and_pushes_the_result(repo):
    claude, codex = _worktree(repo, "claude"), _worktree(repo, "codex")
    (claude / "payments" / "retry.py").write_text(
        "def charge(order):\n    return bank(order, order.id)\n"
    )
    (codex / "checkout.py").write_text("def receipt(order):\n    return {'order': order}\n")
    first = asyncio.run(snapshot(codex, "refs/neutral/room/codex"))["commit"]
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(combine(repo, [first, second], branch="neutral/room/combined"))

    assert result["conflicts"] == [] and result["pushed"] is True
    combined = result["commit"]
    assert _git(repo, "show", f"{combined}:payments/retry.py").endswith("order.id)")
    assert "{'order': order}" in _git(repo, "show", f"{combined}:checkout.py")
    origin = repo.parent / "origin.git"
    assert _git(origin, "rev-parse", "refs/heads/neutral/room/combined") == combined
    # The temporary worktree is gone.
    assert "neutral-combine-" not in _git(repo, "worktree", "list")


def test_combine_never_overwrites_a_combined_branch_someone_else_moved(repo):
    claude = _worktree(repo, "claude")
    (claude / "payments" / "retry.py").write_text("def charge(order):\n    return 1\n")
    first = _git(repo, "rev-parse", "HEAD")
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    pushed = asyncio.run(combine(repo, [first, second], branch="neutral/room/combined"))
    assert pushed["pushed"] is True
    theirs = _move_remote_branch(repo, "neutral/room/combined", "theirs\n")

    again = asyncio.run(
        combine(repo, [first, second], branch="neutral/room/combined", lease=pushed["commit"])
    )

    assert again["pushed"] is False and again["reason"] == "stale"
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral/room/combined") == theirs

    _git(_origin(repo), "update-ref", "-d", "refs/heads/neutral/room/combined")
    recovered = asyncio.run(
        combine(repo, [first, second], branch="neutral/room/combined", lease=pushed["commit"])
    )
    assert recovered["pushed"] is True and recovered["reason"] is None
    assert (
        _git(_origin(repo), "rev-parse", "refs/heads/neutral/room/combined") == recovered["commit"]
    )


def test_combine_names_conflicts_and_leaves_nothing_behind(repo):
    claude, codex = _worktree(repo, "claude"), _worktree(repo, "codex")
    (claude / "checkout.py").write_text("claude\n")
    (codex / "checkout.py").write_text("codex\n")
    first = asyncio.run(snapshot(codex, "refs/neutral/room/codex"))["commit"]
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(combine(repo, [first, second]))

    assert result == {
        "commit": None,
        "conflicts": ["checkout.py"],
        "conflicting": second,
        "pushed": False,
    }
    assert "neutral-combine-" not in _git(repo, "worktree", "list")


def test_combine_names_non_ascii_conflicts_plainly(repo):
    (repo / "café.py").write_text("start\n")
    _git(repo, "add", "café.py")
    _git(repo, "commit", "-qm", "add")
    one, two = _worktree(repo, "one"), _worktree(repo, "two")
    (one / "café.py").write_text("one\n")
    (two / "café.py").write_text("two\n")
    first = asyncio.run(snapshot(one, "refs/neutral/room/one"))["commit"]
    second = asyncio.run(snapshot(two, "refs/neutral/room/two"))["commit"]

    result = asyncio.run(combine(repo, [first, second]))

    assert result["conflicts"] == ["café.py"]


def test_combine_refuses_a_change_from_another_repository(repo):
    with pytest.raises(RoomGitError, match="push their branch"):
        asyncio.run(combine(repo, ["f" * 40]))


@pytest.mark.parametrize("ref", ["refs/heads/main", "refs/neutral/../heads/main", "refs/neutral/"])
def test_snapshot_writes_only_neutral_refs(repo, ref):
    with pytest.raises(RoomGitError):
        asyncio.run(snapshot(repo, ref))


# ---------------------------------------------------------------------------
# Sharing each turn through the remote, and early conflict warnings
# ---------------------------------------------------------------------------


def _origin(repo: Path) -> Path:
    return repo.parent / "origin.git"


def test_publish_pushes_the_snapshot_without_touching_the_agents_branch(repo):
    claude = _worktree(repo, "claude")
    (claude / "checkout.py").write_text("def receipt(order):\n    return [order]\n")
    (claude / "notes.txt").write_text("untracked\n")
    head = _git(claude, "rev-parse", "HEAD")
    status = _git(claude, "status", "--porcelain")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(publish(claude, snap, "neutral-wip/room/claude"))

    assert result == {"pushed": True, "sha": snap, "reason": None}
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral-wip/room/claude") == snap
    assert _git(claude, "rev-parse", "HEAD") == head
    assert _git(claude, "status", "--porcelain") == status


def test_publish_replaces_the_agents_previous_turn(repo):
    claude = _worktree(repo, "claude")
    (claude / "checkout.py").write_text("one\n")
    first = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    asyncio.run(publish(claude, first, "neutral-wip/room/claude"))
    (claude / "checkout.py").write_text("two\n")
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    assert (
        asyncio.run(publish(claude, second, "neutral-wip/room/claude", lease=first))["pushed"]
        is True
    )
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral-wip/room/claude") == second


def _move_remote_branch(repo: Path, branch: str, text: str) -> str:
    """Someone else pushes their own commit to *branch* on the shared remote."""
    other = repo.parent / "someone-else"
    _git(repo.parent, "clone", "-q", str(_origin(repo)), str(other))
    _git(other, "config", "user.email", "other@example.com")
    _git(other, "config", "user.name", "Other")
    (other / "checkout.py").write_text(text)
    _git(other, "commit", "-qam", "theirs")
    _git(other, "push", "-q", "--force", "origin", f"HEAD:refs/heads/{branch}")
    return _git(other, "rev-parse", "HEAD")


def test_publish_never_overwrites_a_branch_someone_else_moved(repo):
    claude = _worktree(repo, "claude")
    (claude / "checkout.py").write_text("one\n")
    first = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    assert asyncio.run(publish(claude, first, "neutral-wip/room/claude"))["pushed"] is True
    theirs = _move_remote_branch(repo, "neutral-wip/room/claude", "theirs\n")
    (claude / "checkout.py").write_text("two\n")
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(publish(claude, second, "neutral-wip/room/claude", lease=first))

    assert result == {"pushed": False, "sha": None, "reason": "stale"}
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral-wip/room/claude") == theirs


def test_publish_recovers_once_the_moved_branch_is_deleted(repo):
    claude = _worktree(repo, "claude")
    (claude / "checkout.py").write_text("one\n")
    first = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    assert asyncio.run(publish(claude, first, "neutral-wip/room/claude"))["pushed"] is True
    _move_remote_branch(repo, "neutral-wip/room/claude", "theirs\n")
    (claude / "checkout.py").write_text("two\n")
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    stale = asyncio.run(publish(claude, second, "neutral-wip/room/claude", lease=first))
    assert stale["reason"] == "stale"
    _git(_origin(repo), "update-ref", "-d", "refs/heads/neutral-wip/room/claude")

    # The server still holds the old lease; the branch is gone, so it is created again.
    result = asyncio.run(publish(claude, second, "neutral-wip/room/claude", lease=first))

    assert result == {"pushed": True, "sha": second, "reason": None}
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral-wip/room/claude") == second


def test_a_first_publish_never_overwrites_an_existing_branch(repo):
    theirs = _move_remote_branch(repo, "neutral-wip/room/claude", "theirs\n")
    head = _git(repo, "rev-parse", "HEAD")

    result = asyncio.run(publish(repo, head, "neutral-wip/room/claude"))

    assert result == {"pushed": False, "sha": None, "reason": "stale"}
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral-wip/room/claude") == theirs


def test_publish_refuses_a_lease_that_is_not_a_commit(repo):
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(RoomGitError):
        asyncio.run(publish(repo, head, "neutral-wip/room/claude", lease="main"))


def test_publish_without_a_remote_says_so(tmp_path):
    work = tmp_path / "solo"
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "a.txt").write_text("a\n")
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    head = _git(work, "rev-parse", "HEAD")

    assert asyncio.run(publish(work, head, "neutral-wip/room/claude")) == {
        "pushed": False,
        "sha": None,
        "reason": "no_remote",
    }


def test_publish_a_refused_push_is_reported_not_raised(repo):
    hook = _origin(repo) / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    head = _git(repo, "rev-parse", "HEAD")

    result = asyncio.run(publish(repo, head, "neutral-wip/room/claude"))

    assert result == {"pushed": False, "sha": None, "reason": "rejected"}


def test_publish_runs_no_local_hooks(repo):
    marker = repo.parent / "hook-ran"
    hook = repo / ".git" / "hooks" / "pre-push"
    hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n")
    hook.chmod(0o755)
    head = _git(repo, "rev-parse", "HEAD")

    assert asyncio.run(publish(repo, head, "neutral-wip/room/claude"))["pushed"] is True
    assert not marker.exists()


@pytest.mark.parametrize(
    "branch",
    [
        "main",
        "refs/heads/main",
        "neutral-wip/../main",
        "neutral-wip/room",
        "-f/x/y",
        "other/r/k",
        # The agent's own working branch is never force-pushed.
        "neutral/room/claude",
    ],
)
def test_publish_writes_only_the_rooms_own_branches(repo, branch):
    head = _git(repo, "rev-parse", "HEAD")
    with pytest.raises(RoomGitError):
        asyncio.run(publish(repo, head, branch))


def _shared_turn(repo: Path, key: str, path: str, text: str) -> str:
    tree = _worktree(repo, key)
    (tree / path).write_text(text)
    snap = asyncio.run(snapshot(tree, f"refs/neutral/room/{key}"))["commit"]
    assert asyncio.run(publish(tree, snap, f"neutral-wip/room/{key}"))["pushed"] is True
    return snap


def _lines(*lines: str) -> str:
    return "".join(f"{line}\n" for line in lines)


def test_trial_merge_names_the_overlapping_files_and_lines(repo):
    base = [f"line {n}" for n in range(1, 11)]
    (repo / "payments.py").write_text(_lines(*base))
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "payments")
    _git(repo, "push", "origin", "main")
    claude_lines = [*base[:3], "claude 4", "claude 5", *base[5:]]
    codex_lines = [*base[:3], "codex 4", "codex 5", *base[5:]]
    claude = _shared_turn(repo, "claude", "payments.py", _lines(*claude_lines))
    codex = _shared_turn(repo, "codex", "payments.py", _lines(*codex_lines))
    status = _git(repo, "status", "--porcelain")
    worktrees = _git(repo, "worktree", "list")

    result = asyncio.run(trial_merge(repo, "neutral-wip/room/", ["claude", "codex"]))

    assert result["checked"] is True
    assert result["heads"] == {"claude": claude, "codex": codex}
    assert result["pairs"] == [
        {"a": "claude", "b": "codex", "paths": [{"path": "payments.py", "lines": [4, 5]}]}
    ]
    # In memory only: no file or worktree of the room's checkout changed.
    assert _git(repo, "status", "--porcelain") == status
    assert _git(repo, "worktree", "list") == worktrees


def test_trial_merge_of_separate_files_is_clean(repo):
    _shared_turn(repo, "claude", "payments/retry.py", "retry\n")
    _shared_turn(repo, "codex", "checkout.py", "receipt\n")

    result = asyncio.run(trial_merge(repo, "neutral-wip/room/", ["claude", "codex"]))

    assert result["checked"] is True and result["pairs"] == []


def test_trial_merge_skips_agents_that_have_not_shared_yet(repo):
    _shared_turn(repo, "claude", "checkout.py", "claude\n")

    result = asyncio.run(trial_merge(repo, "neutral-wip/room/", ["claude", "codex"]))

    assert result["heads"] == {"claude": result["heads"]["claude"]}
    assert result["missing"] == ["codex"]
    assert result["pairs"] == []


def test_trial_merge_without_a_remote_is_not_a_clean_result(tmp_path):
    work = tmp_path / "solo"
    _git(tmp_path, "init", "-b", "main", str(work))
    result = asyncio.run(trial_merge(work, "neutral-wip/room/", ["claude"]))
    assert result == {
        "checked": False,
        "reason": "no_remote",
        "heads": {},
        "missing": [],
        "pairs": [],
    }


@pytest.mark.parametrize(
    ("prefix", "keys"),
    [
        ("neutral-wip/room", ["claude"]),
        ("refs/heads/", ["claude"]),
        ("neutral-wip/../", ["claude"]),
        ("neutral-wip/room/", ["../main"]),
        ("neutral-wip/room/", [f"k{n}" for n in range(13)]),
        ("neutral/room/", ["claude"]),
    ],
)
def test_trial_merge_refuses_names_outside_the_room(repo, prefix, keys):
    with pytest.raises(RoomGitError):
        asyncio.run(trial_merge(repo, prefix, keys))


def _local_turn(repo: Path, key: str, path: str, text: str) -> str:
    tree = _worktree(repo, key)
    (tree / path).write_text(text)
    return asyncio.run(snapshot(tree, f"refs/neutral/room/{key}"))["commit"]


@pytest.fixture
def solo(tmp_path):
    work = tmp_path / "solo"
    _git(tmp_path, "init", "-b", "main", str(work))
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "payments.py").write_text(_lines(*(f"line {n}" for n in range(1, 11))))
    _git(work, "add", ".")
    _git(work, "commit", "-m", "start")
    return work


def test_local_trial_merge_without_remote_finds_overlap(solo):
    base = [f"line {n}" for n in range(1, 11)]
    claude = _local_turn(solo, "claude", "payments.py", _lines(*base[:3], "claude 4", *base[4:]))
    codex = _local_turn(solo, "codex", "payments.py", _lines(*base[:3], "codex 4", *base[4:]))

    result = asyncio.run(local_trial_merge(solo, "room", ["claude", "codex"]))

    assert result == {
        "checked": True,
        "local": True,
        "heads": {"claude": claude, "codex": codex},
        "missing": [],
        "pairs": [
            {"a": "claude", "b": "codex", "paths": [{"path": "payments.py", "lines": [4, 4]}]}
        ],
    }


def test_local_trial_merge_clean(solo):
    (solo / "checkout.py").write_text("receipt\n")
    _git(solo, "add", ".")
    _git(solo, "commit", "-m", "checkout")
    _local_turn(solo, "claude", "payments.py", "claude\n")
    _local_turn(solo, "codex", "checkout.py", "codex\n")

    result = asyncio.run(local_trial_merge(solo, "room", ["claude", "codex"]))

    assert result["checked"] is True and result["local"] is True
    assert result["pairs"] == [] and result["missing"] == []


def test_local_trial_merge_missing_ref_listed(solo):
    claude = _local_turn(solo, "claude", "payments.py", "claude\n")

    result = asyncio.run(local_trial_merge(solo, "room", ["claude", "codex"]))

    assert result["heads"] == {"claude": claude}
    assert result["missing"] == ["codex"]
    assert result["pairs"] == []


def test_local_trial_merge_touches_no_worktree(repo):
    _local_turn(repo, "claude", "checkout.py", "claude\n")
    _local_turn(repo, "codex", "checkout.py", "codex\n")
    trees = [repo, repo.parent / "claude", repo.parent / "codex"]
    before = [(_git(t, "status", "--porcelain"), _git(t, "rev-parse", "HEAD")) for t in trees]
    refs = _git(repo, "for-each-ref")
    worktrees = _git(repo, "worktree", "list")
    remote_heads = _git(repo, "ls-remote", "origin")

    result = asyncio.run(local_trial_merge(repo, "room", ["claude", "codex"]))

    assert result["checked"] is True and [p["a"] for p in result["pairs"]] == ["claude"]
    after = [(_git(t, "status", "--porcelain"), _git(t, "rev-parse", "HEAD")) for t in trees]
    assert after == before
    # No fetch and no new refs: only snapshot refs already on this computer are read.
    assert _git(repo, "for-each-ref") == refs
    assert _git(repo, "worktree", "list") == worktrees
    assert _git(repo, "ls-remote", "origin") == remote_heads


def test_local_trial_merge_git_failure_is_not_a_clean_result(solo, monkeypatch):

    _local_turn(solo, "claude", "payments.py", "claude\n")
    _local_turn(solo, "codex", "payments.py", "codex\n")

    async def cannot_merge(*_args):
        return None

    monkeypatch.setattr(neutral_room_git, "_pair_conflicts", cannot_merge)
    result = asyncio.run(local_trial_merge(solo, "room", ["claude", "codex"]))

    assert result["checked"] is False and result["reason"] == "git"
    assert result["pairs"] == []


@pytest.mark.parametrize(
    ("room", "keys"),
    [
        ("", ["claude"]),
        ("..", ["claude"]),
        ("room/other", ["claude"]),
        ("-room", ["claude"]),
        ("room", ["../main"]),
        ("room", ["a/b"]),
        ("room", [f"k{n}" for n in range(13)]),
    ],
)
def test_local_trial_merge_refuses_names_outside_the_room(solo, room, keys):
    with pytest.raises(RoomGitError):
        asyncio.run(local_trial_merge(solo, room, keys))


def test_the_runner_serves_local_trial_merge(solo):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes
    from zof_neutral.server.feature_flags import Feature, FeatureFlags

    claude = _local_turn(solo, "claude", "payments.py", "claude\n")
    app = FastAPI()

    async def workspace_for(session_id):
        return str(solo) if session_id == "s1" else None

    register_neutral_room_routes(
        app, workspace_for, features=FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))
    )
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/trial_merge_local"

    merged = client.post(url, json={"room": "room", "keys": ["claude", "codex"]})
    assert merged.json() == {
        "checked": True,
        "local": True,
        "heads": {"claude": claude},
        "missing": ["codex"],
        "pairs": [],
    }
    assert client.post(url, json={"room": "room", "keys": "claude"}).status_code == 409
    assert client.post(url, json={"room": "../x", "keys": ["claude"]}).status_code == 409


def test_changed_paths_lists_what_the_agent_changed(repo):
    claude = _worktree(repo, "claude")
    base = _git(claude, "rev-parse", "HEAD")
    (claude / "checkout.py").write_text("changed\n")
    (claude / "payments" / "new.py").write_text("new\n")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    assert asyncio.run(changed_paths(claude, base, snap)) == ["checkout.py", "payments/new.py"]


def test_the_runner_serves_share_trial_merge_and_paths_for_its_session(repo):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    claude = _worktree(repo, "claude")
    base = _git(claude, "rev-parse", "HEAD")
    (claude / "checkout.py").write_text("changed\n")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    app = FastAPI()

    async def workspace_for(session_id):
        return str(claude) if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for)
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/"

    shared = client.post(url + "publish", json={"commit": snap, "branch": "neutral-wip/r/claude"})
    assert shared.json() == {"pushed": True, "sha": snap, "reason": None}
    merged = client.post(
        url + "trial_merge", json={"prefix": "neutral-wip/r/", "keys": ["claude"]}
    )
    assert merged.json() == {
        "checked": True,
        "heads": {"claude": snap},
        "missing": [],
        "pairs": [],
    }
    paths = client.post(url + "paths", json={"from": base, "to": snap})
    assert paths.json() == {"paths": ["checkout.py"]}
    refused = client.post(url + "publish", json={"commit": snap, "branch": "main"})
    assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    bad_keys = client.post(url + "trial_merge", json={"prefix": "neutral-wip/r/", "keys": "x"})
    assert bad_keys.status_code == 409
    unknown = client.post("/v1/sessions/s2/neutral/paths", json={"from": base, "to": snap})
    assert unknown.status_code == 409


def _author_of(repo: Path, commit: str) -> str:
    return _git(repo, "log", "-1", "--format=%an <%ae>|%cn <%ce>", commit)


def test_snapshot_uses_given_author(repo):
    (repo / "checkout.py").write_text("changed\n")
    author = {"name": "Builder (added by Sam)", "email": "builder-2@neutral.invalid"}

    snap = asyncio.run(snapshot(repo, "refs/neutral/room/builder-2", author=author))

    assert _author_of(repo, snap["commit"]) == (
        "Builder (added by Sam) <builder-2@neutral.invalid>|Zof Neutral <neutral@zof.invalid>"
    )


@pytest.mark.parametrize(
    "author",
    [
        {"name": "x" * 81, "email": "builder@neutral.invalid"},
        {"name": "", "email": "builder@neutral.invalid"},
        {"name": "Builder\nEvil", "email": "builder@neutral.invalid"},
        {"name": "Builder <x@y>", "email": "builder@neutral.invalid"},
        {"name": "Builder", "email": "builder@example.com"},
        {"name": "Builder", "email": "bad key@neutral.invalid"},
        {"name": "Builder", "email": "a@b@neutral.invalid"},
        {"name": "Builder", "email": "@neutral.invalid"},
        {"name": "Builder", "email": "x" * 81 + "@neutral.invalid"},
        {"name": 5, "email": "builder@neutral.invalid"},
        {"name": "Builder"},
        "Builder",
    ],
)
def test_snapshot_rejects_bad_author(repo, author):
    (repo / "checkout.py").write_text("changed\n")
    with pytest.raises(RoomGitError):
        asyncio.run(snapshot(repo, "refs/neutral/room/builder", author=author))
    assert _git(repo, "for-each-ref", "refs/neutral/") == ""


def test_snapshot_default_author_unchanged(repo):
    (repo / "checkout.py").write_text("changed\n")

    snap = asyncio.run(snapshot(repo, "refs/neutral/room/codex"))

    assert _author_of(repo, snap["commit"]) == (
        "Zof Neutral <neutral@zof.invalid>|Zof Neutral <neutral@zof.invalid>"
    )


def test_the_snapshot_route_passes_the_author_and_refuses_a_bad_one(repo):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    (repo / "checkout.py").write_text("changed\n")
    app = FastAPI()

    async def workspace_for(session_id):
        return str(repo)

    register_neutral_room_routes(app, workspace_for)
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/snapshot"
    author = {"name": "Reviewer (added by Lee)", "email": "reviewer@neutral.invalid"}

    done = client.post(url, json={"ref": "refs/neutral/room/reviewer", "author": author})
    assert done.status_code == 200
    assert _author_of(repo, done.json()["commit"]).startswith(
        "Reviewer (added by Lee) <reviewer@neutral.invalid>|"
    )
    for bad in ({"name": "Reviewer", "email": "reviewer@example.com"}, "Reviewer", 7):
        refused = client.post(url, json={"ref": "refs/neutral/room/other", "author": bad})
        assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    plain = client.post(url, json={"ref": "refs/neutral/room/plain"})
    assert _author_of(repo, plain.json()["commit"]).startswith(
        "Zof Neutral <neutral@zof.invalid>|"
    )


def test_room_folder_in_repo_keeps_the_workspace_and_names_its_toplevel(repo):
    assert asyncio.run(room_folder(repo, "r1")) == {
        "folder": str(repo.resolve()),
        "toplevel": str(repo.resolve()),
        "created": False,
        "has_commit": True,
    }
    # A room opened in a monorepo subfolder keeps its members in that subfolder.
    sub = repo / "payments"
    assert asyncio.run(room_folder(sub, "r1")) == {
        "folder": str(sub.resolve()),
        "toplevel": str(repo.resolve()),
        "created": False,
        "has_commit": True,
    }
    assert not (repo / "rooms").exists()


def test_room_folder_outside_git_creates_repo_with_baseline_commit(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "notes.txt").write_text("hello\n")

    result = asyncio.run(room_folder(plain, "a1b2c3"))

    folder = (plain / "rooms" / "a1b2c3").resolve()
    assert result == {
        "folder": str(folder),
        "toplevel": str(folder),
        "created": True,
        "has_commit": True,
    }
    assert _git(folder, "rev-parse", "--show-toplevel") == str(folder)
    assert _git(folder, "branch", "--show-current") == "main"
    assert (
        _git(folder, "log", "--format=%s|%an|%ae") == "Room folder|Zof Neutral|neutral@zof.invalid"
    )
    assert _git(folder, "status", "--porcelain") == ""
    assert not (plain / ".git").exists()


def test_room_folder_reuses_existing_room_repo(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    first = asyncio.run(room_folder(plain, "r1"))
    head = _git(Path(first["folder"]), "rev-parse", "HEAD")

    again = asyncio.run(room_folder(plain, "r1"))

    assert again == {**first, "created": False}
    assert _git(Path(again["folder"]), "rev-parse", "HEAD") == head


def test_room_folder_finishes_a_room_repo_left_without_a_commit(tmp_path):
    plain = tmp_path / "plain"
    half = plain / "rooms" / "r1"
    half.mkdir(parents=True)
    _git(half, "init", "-b", "main")

    result = asyncio.run(room_folder(plain, "r1"))

    assert result["created"] is False
    assert _git(half, "log", "--format=%s") == "Room folder"


def test_room_folder_says_when_the_workspace_repo_has_no_commit(tmp_path):
    empty = tmp_path / "empty"
    empty.mkdir()
    _git(empty, "init", "-b", "main")

    result = asyncio.run(room_folder(empty, "r1"))

    # The server tells "no commit yet" from "no such base branch" by this.
    assert (result["created"], result["has_commit"]) == (False, False)


def test_room_folder_counts_a_commit_on_another_branch(tmp_path):
    repo = tmp_path / "unborn"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(
        repo,
        "-c",
        "user.email=dev@example.com",
        "-c",
        "user.name=Dev",
        "commit",
        "--allow-empty",
        "-m",
        "start",
    )
    # HEAD names a branch with no commit yet, while main has one.
    _git(repo, "symbolic-ref", "HEAD", "refs/heads/fresh")

    result = asyncio.run(room_folder(repo, "r1"))

    assert (result["created"], result["has_commit"]) == (False, True)


def test_room_folder_still_answers_when_git_cannot_list_branches(tmp_path, monkeypatch):
    repo = tmp_path / "broken"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    real = neutral_room_git._git_sync

    def no_listing(args, cwd, **kwargs):
        if args[0] == "for-each-ref":
            return neutral_room_git._Result(128, "", "fatal: broken")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", no_listing)

    answer = asyncio.run(room_folder(repo, "r1"))

    # The folder still works; only the commit hint is left out, so the server says both causes.
    assert answer["folder"] == str(repo.resolve())
    assert "has_commit" not in answer


@pytest.mark.parametrize("file", [False, True])
def test_room_folder_refuses_non_repo_folder(tmp_path, file):
    taken = tmp_path / "rooms" / "r1"
    taken.parent.mkdir()
    if file:
        taken.write_text("not a folder\n")
    else:
        taken.mkdir()

    with pytest.raises(RoomGitError, match="rooms/r1 already exists and isn't a room folder"):
        asyncio.run(room_folder(tmp_path, "r1"))
    assert not (tmp_path / "rooms" / ".git").exists()
    assert file or not (taken / ".git").exists()


@pytest.mark.parametrize("slug", ["../x", "A", "", "x/y", "-x", "a" * 41, "..", "r1\n"])
def test_room_folder_rejects_bad_slug(tmp_path, slug):
    with pytest.raises(RoomGitError, match="Invalid room name"):
        asyncio.run(room_folder(tmp_path, slug))
    assert not (tmp_path / "rooms").exists()


def test_room_folder_refuses_a_rooms_link_that_leaves_the_workspace(tmp_path):
    plain = tmp_path / "plain"
    plain.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (plain / "rooms").symlink_to(elsewhere)

    with pytest.raises(RoomGitError):
        asyncio.run(room_folder(plain, "r1"))
    assert list(elsewhere.iterdir()) == []


def test_room_folder_refuses_a_missing_workspace(tmp_path):
    with pytest.raises(RoomGitError):
        asyncio.run(room_folder(tmp_path / "gone", "r1"))


def test_room_folder_never_reads_a_git_error_as_not_git(tmp_path, monkeypatch):
    plain = tmp_path / "plain"
    plain.mkdir()
    # Any git failure other than "not a git repository" must not create a nested repo.
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "broken"))
    (tmp_path / "broken").write_text("gitdir: nowhere\n")

    with pytest.raises(RoomGitError):
        asyncio.run(room_folder(plain, "r1"))
    assert not (plain / "rooms").exists()


def test_room_folder_runs_no_hooks(tmp_path, monkeypatch):
    marker = tmp_path / "hook-ran"
    template = tmp_path / "template"
    (template / "hooks").mkdir(parents=True)
    for name in ("pre-commit", "post-commit", "commit-msg"):
        hook = template / "hooks" / name
        hook.write_text(f"#!/bin/sh\ntouch '{marker.as_posix()}'\n")
        hook.chmod(0o755)
    monkeypatch.setenv("GIT_TEMPLATE_DIR", str(template))
    plain = tmp_path / "plain"
    plain.mkdir()

    result = asyncio.run(room_folder(plain, "r1"))

    assert result["created"] is True
    assert not marker.exists()
    assert not (Path(result["folder"]) / ".git" / "hooks" / "post-commit").exists()


def test_the_runner_serves_room_folder_for_its_session(tmp_path):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    plain = tmp_path / "plain"
    plain.mkdir()
    app = FastAPI()

    async def workspace_for(session_id):
        return str(plain) if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for)
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/room_folder"

    made = client.post(url, json={"slug": "r1"})
    folder = str((plain / "rooms" / "r1").resolve())
    assert made.status_code == 200
    assert made.json() == {
        "folder": folder,
        "toplevel": folder,
        "created": True,
        "has_commit": True,
    }
    assert client.post(url, json={"slug": "r1"}).json()["created"] is False
    for bad in ({"slug": "../x"}, {"slug": 7}, {}):
        refused = client.post(url, json=bad)
        assert refused.status_code == 409 and refused.json()["error"] == "room_git"
    unknown = client.post("/v1/sessions/s2/neutral/room_folder", json={"slug": "r1"})
    assert unknown.status_code == 409


@pytest.mark.parametrize(
    "where", ["slug_loop", "rooms_loop", "locked_workspace", "locked_rooms", "long_name"]
)
def test_the_runner_refuses_a_room_folder_it_cannot_read(tmp_path, where):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from zof_neutral.runner.neutral_room_git import register_neutral_room_routes

    plain = tmp_path / "plain"
    (plain / "rooms").mkdir(parents=True)
    locked = tmp_path / "locked"
    (locked / "inner").mkdir(parents=True)
    if where == "slug_loop":
        (plain / "rooms" / "r1").symlink_to("r1")
    elif where == "rooms_loop":
        (plain / "rooms").rmdir()
        (plain / "rooms").symlink_to("rooms")
    workspace = {
        "locked_workspace": locked / "inner",
        "long_name": tmp_path / ("x" * 300),
    }.get(where, plain)
    shut = {"locked_workspace": locked, "locked_rooms": plain / "rooms"}.get(where)
    app = FastAPI()

    async def workspace_for(session_id):
        return str(workspace)

    register_neutral_room_routes(app, workspace_for)
    client = TestClient(app, raise_server_exceptions=False)
    if shut is not None:
        shut.chmod(0o000)
    try:
        refused = client.post("/v1/sessions/s1/neutral/room_folder", json={"slug": "r1"})
    finally:
        if shut is not None:
            shut.chmod(0o755)

    assert refused.status_code == 409 and refused.json()["error"] == "room_git"


def test_push_combined_pushes_the_reported_commit_with_its_lease(repo):
    claude = _worktree(repo, "claude")
    (claude / "payments" / "retry.py").write_text("def charge(order):\n    return 2\n")
    first = _git(repo, "rev-parse", "HEAD")
    second = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    combined = asyncio.run(combine(repo, [first, second]))["commit"]

    pushed = asyncio.run(push_combined(repo, combined, "neutral/room/combined"))
    assert pushed == {"pushed": True, "reason": None}
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral/room/combined") == combined

    theirs = _move_remote_branch(repo, "neutral/room/combined", "theirs\n")
    again = asyncio.run(push_combined(repo, second, "neutral/room/combined", combined))
    assert again == {"pushed": False, "reason": "stale"}
    assert _git(_origin(repo), "rev-parse", "refs/heads/neutral/room/combined") == theirs


@pytest.mark.parametrize(
    ("commit", "branch", "lease"),
    [
        ("not-a-sha", "neutral/room/combined", None),
        ("a" * 40, "main", None),
        ("a" * 40, "neutral/../main", None),
        ("a" * 40, "neutral/room/combined", "nope"),
    ],
)
def test_push_combined_refuses_bad_input(repo, commit, branch, lease):
    with pytest.raises(RoomGitError):
        asyncio.run(push_combined(repo, commit, branch, lease))


def test_push_combined_refuses_a_commit_that_is_not_here(repo):
    with pytest.raises(RoomGitError):
        asyncio.run(push_combined(repo, "f" * 40, "neutral/room/combined"))
