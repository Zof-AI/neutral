"""Secret-looking files never enter a room snapshot or checkpoint, and nothing pushes them."""

import asyncio
import subprocess
from pathlib import Path

import pytest

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    checkpoint,
    combine,
    publish,
    push_branch,
    push_combined,
    snapshot,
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


def _paths(cwd: Path, commit: str) -> set[str]:
    return set(_git(cwd, "ls-tree", "-r", "--name-only", commit).splitlines())


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "-q", "-b", "main", str(origin))
    work = tmp_path / "work"
    _git(tmp_path, "clone", "-q", str(origin), str(work))
    _git(work, "config", "user.email", "dev@example.com")
    _git(work, "config", "user.name", "Dev")
    (work / "app.py").write_text("print('hi')\n")
    (work / "deploy.tfvars").write_text("region = 1\n")
    _git(work, "add", ".")
    _git(work, "commit", "-q", "-m", "start")
    _git(work, "push", "-q", "origin", "main")
    return work


def _agent(repo: Path, name: str = "claude") -> Path:
    path = repo.parent / name
    _git(repo, "worktree", "add", "-q", "-b", f"neutral/room/{name}", str(path))
    return path


def _with_secrets(tree: Path) -> None:
    (tree / "app.py").write_text("print('changed')\n")
    (tree / ".env").write_text("TOKEN=placeholder\n")
    (tree / "config").mkdir()
    (tree / "config" / "id_ed25519").write_text("not a real key\n")
    (tree / "deploy.tfvars").write_text("region = 2\n")


def test_snapshot_leaves_out_secret_looking_files(repo):
    claude = _agent(repo)
    _with_secrets(claude)
    status = _git(claude, "status", "--porcelain")

    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))

    files = _paths(claude, snap["commit"])
    assert "app.py" in files
    assert ".env" not in files and "config/id_ed25519" not in files
    assert _git(claude, "show", f"{snap['commit']}:app.py") == "print('changed')"
    # A tracked secret-looking file keeps the committed version, not the agent's edit.
    assert _git(claude, "show", f"{snap['commit']}:deploy.tfvars") == "region = 1"
    # The agent's own files stay as they were.
    assert _git(claude, "status", "--porcelain") == status
    assert (claude / ".env").read_text() == "TOKEN=placeholder\n"


def test_a_snapshot_of_only_secrets_is_its_head(repo):
    claude = _agent(repo)
    (claude / ".env").write_text("TOKEN=placeholder\n")

    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))

    assert snap["commit"] == snap["head"]


def test_published_snapshot_carries_no_secrets(repo):
    claude = _agent(repo)
    _with_secrets(claude)
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(publish(claude, snap, "neutral-wip/room/claude"))

    assert result == {"pushed": True, "sha": snap, "reason": None}
    origin = repo.parent / "origin.git"
    pushed = _paths(origin, "refs/heads/neutral-wip/room/claude")
    assert ".env" not in pushed and "config/id_ed25519" not in pushed


def test_publish_refuses_history_that_commits_a_secret(repo):
    claude = _agent(repo)
    (claude / ".env").write_text("TOKEN=placeholder\n")
    _git(claude, "add", "-f", ".env")
    _git(claude, "commit", "-q", "-m", "agent committed it")
    # Removing it later still leaves it in the history a push would send.
    _git(claude, "rm", "-q", ".env")
    _git(claude, "commit", "-q", "-m", "gone")
    (claude / "app.py").write_text("print('changed')\n")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(publish(claude, snap, "neutral-wip/room/claude"))

    assert result == {"pushed": False, "sha": None, "reason": "secrets"}
    origin = repo.parent / "origin.git"
    assert _git(origin, "branch", "--list", "neutral-wip/*") == ""


def test_combine_never_pushes_a_secret(repo):
    claude, codex = _agent(repo, "claude"), _agent(repo, "codex")
    (claude / "app.py").write_text("print('claude')\n")
    (codex / "notes.md").write_text("notes\n")
    (codex / "service-account-prod.json").write_text("{}\n")
    _git(codex, "add", "-f", "service-account-prod.json")
    _git(codex, "commit", "-q", "-m", "agent committed it")
    first = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    second = asyncio.run(snapshot(codex, "refs/neutral/room/codex"))["commit"]

    result = asyncio.run(combine(repo, [first, second], branch="neutral/room/combined"))

    assert result["pushed"] is False and result["reason"] == "secrets"
    assert result["commit"] is not None
    origin = repo.parent / "origin.git"
    assert _git(origin, "branch", "--list", "neutral/*") == ""


def test_combine_of_clean_snapshots_still_pushes(repo):
    claude, codex = _agent(repo, "claude"), _agent(repo, "codex")
    (claude / "app.py").write_text("print('claude')\n")
    (codex / "notes.md").write_text("notes\n")
    (codex / ".env.local").write_text("TOKEN=placeholder\n")
    first = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    second = asyncio.run(snapshot(codex, "refs/neutral/room/codex"))["commit"]

    result = asyncio.run(combine(repo, [first, second], branch="neutral/room/combined"))

    assert result["pushed"] is True
    origin = repo.parent / "origin.git"
    pushed = _paths(origin, "refs/heads/neutral/room/combined")
    assert "notes.md" in pushed and ".env.local" not in pushed


def test_checkpoint_commits_the_work_but_not_secrets(repo):
    claude = _agent(repo)
    _with_secrets(claude)

    result = asyncio.run(checkpoint(claude))

    assert result["created"] is True
    files = _paths(claude, result["commit"])
    assert "app.py" in files and ".env" not in files and "config/id_ed25519" not in files
    assert _git(claude, "show", f"{result['commit']}:deploy.tfvars") == "region = 1"
    # The secret files are still the agent's, on disk and untracked or modified.
    assert (claude / ".env").exists()


def test_push_branch_refuses_a_branch_that_commits_a_secret(repo):
    claude = _agent(repo)
    (claude / "client_secret_web.json").write_text("{}\n")
    _git(claude, "add", "-f", "client_secret_web.json")
    _git(claude, "commit", "-q", "-m", "agent committed it")

    result = asyncio.run(push_branch(claude, "neutral/room/claude"))

    assert result == {"pushed": False, "reason": "secrets"}
    origin = repo.parent / "origin.git"
    assert _git(origin, "branch", "--list", "neutral/*") == ""


def test_push_branch_of_a_clean_checkpoint_pushes(repo):
    claude = _agent(repo)
    _with_secrets(claude)
    asyncio.run(checkpoint(claude))

    assert asyncio.run(push_branch(claude, "neutral/room/claude")) == {
        "pushed": True,
        "reason": None,
    }


def test_publish_refuses_a_secret_added_and_removed_on_a_merged_side_branch(repo):
    claude = _agent(repo)
    _git(claude, "checkout", "-q", "-b", "side")
    (claude / ".env").write_text("TOKEN=placeholder\n")
    _git(claude, "add", "-f", ".env")
    _git(claude, "commit", "-q", "-m", "add")
    _git(claude, "rm", "-q", ".env")
    _git(claude, "commit", "-q", "-m", "remove")
    _git(claude, "checkout", "-q", "neutral/room/claude")
    (claude / "app.py").write_text("print('changed')\n")
    _git(claude, "commit", "-q", "-am", "main line")
    _git(claude, "merge", "-q", "--no-ff", "-m", "merge side", "side")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]

    result = asyncio.run(publish(claude, snap, "neutral-wip/room/claude"))

    assert result == {"pushed": False, "sha": None, "reason": "secrets"}
    assert _git(repo.parent / "origin.git", "branch", "--list", "neutral-wip/*") == ""


def test_a_local_remote_tracking_ref_does_not_count_as_on_origin(repo):
    claude = _agent(repo)
    (claude / ".env").write_text("TOKEN=placeholder\n")
    _git(claude, "add", "-f", ".env")
    _git(claude, "commit", "-q", "-m", "agent committed it")
    # The agent can write any ref locally; only what the remote holds counts.
    _git(claude, "update-ref", "refs/remotes/origin/main", "HEAD")
    commit = _git(claude, "rev-parse", "HEAD")

    result = asyncio.run(publish(claude, commit, "neutral-wip/room/claude"))

    assert result == {"pushed": False, "sha": None, "reason": "secrets"}
    assert asyncio.run(push_branch(claude, "neutral/room/claude")) == {
        "pushed": False,
        "reason": "secrets",
    }


def test_a_secret_already_on_origin_does_not_block(repo):
    claude = _agent(repo)
    (claude / "app.py").write_text("print('changed')\n")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    # deploy.tfvars is in the history, but that history is already on the remote.
    assert asyncio.run(publish(claude, snap, "neutral-wip/room/claude"))["pushed"] is True


def test_an_unreadable_remote_refuses_the_push(repo, tmp_path):
    claude = _agent(repo)
    (claude / "app.py").write_text("print('changed')\n")
    snap = asyncio.run(snapshot(claude, "refs/neutral/room/claude"))["commit"]
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))

    assert asyncio.run(publish(claude, snap, "neutral-wip/room/claude")) == {
        "pushed": False,
        "sha": None,
        "reason": "rejected",
    }
    assert asyncio.run(push_branch(claude, "neutral/room/claude")) == {
        "pushed": False,
        "reason": "error",
    }
    combined = asyncio.run(combine(repo, [snap], branch="neutral/room/combined"))
    assert combined["pushed"] is False and combined["reason"] == "rejected"


def test_replace_objects_cannot_hide_a_secret_commit(repo):
    claude = _agent(repo)
    (claude / ".env").write_text("TOKEN=placeholder\n")
    _git(claude, "add", "-f", ".env")
    _git(claude, "commit", "-q", "-m", "agent committed it")
    secret = _git(claude, "rev-parse", "HEAD")
    # A replacement makes the secret commit look like the clean commit already on origin.
    _git(claude, "replace", secret, _git(claude, "rev-parse", "HEAD~1"))

    result = asyncio.run(publish(claude, secret, "neutral-wip/room/claude"))

    assert result == {"pushed": False, "sha": None, "reason": "secrets"}


def test_push_combined_never_pushes_a_secret(repo):
    codex = _agent(repo, "codex")
    (codex / "service-account-prod.json").write_text("{}\n")
    _git(codex, "add", "-f", "service-account-prod.json")
    _git(codex, "commit", "-q", "-m", "agent committed it")
    commit = _git(codex, "rev-parse", "HEAD")

    result = asyncio.run(push_combined(repo, commit, "neutral/room/combined"))

    assert result == {"pushed": False, "reason": "secrets"}
    assert _git(repo.parent / "origin.git", "branch", "--list", "neutral/*") == ""
