"""Moving an agent's branch onto the room branch after the room moved on."""

import asyncio
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner import neutral_room_git
from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    rebase_onto,
    register_neutral_room_routes,
    snapshot,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))

_REF = "refs/neutral/room-a/agent-1"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(cwd: Path, path: str, text: str, message: str) -> str:
    (cwd / path).write_text(text)
    _git(cwd, "add", path)
    _git(cwd, "commit", "-m", message)
    return _git(cwd, "rev-parse", "HEAD")


@pytest.fixture
def room(tmp_path):
    """A room branch ``main`` and an agent worktree on its own branch from the same base."""
    folder = tmp_path / "room"
    folder.mkdir()
    _git(folder, "init", "-b", "main")
    _git(folder, "config", "user.email", "dev@example.com")
    _git(folder, "config", "user.name", "Dev")
    _commit(folder, "app.py", "def run():\n    return 1\n", "start")
    agent = tmp_path / "agent"
    _git(folder, "worktree", "add", "-b", "neutral/room-a/agent-1", str(agent))
    return folder, agent


def _state(agent: Path) -> tuple[str, str]:
    return _git(agent, "rev-parse", "HEAD"), _git(agent, "status", "--porcelain=v1")


def test_rebase_moves_agent_commits_onto_new_room_head(room):
    folder, agent = room
    _commit(agent, "notes.py", "NOTE = 'agent'\n", "agent work")
    landed = _commit(folder, "landed.py", "DONE = True\n", "landed work")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["conflicts"] == []
    assert result["rebased"] is True
    assert _git(agent, "rev-parse", "HEAD") == result["head"]
    assert _git(agent, "rev-parse", "HEAD~1") == landed
    assert _git(agent, "log", "-1", "--format=%s") == "agent work"
    assert _git(agent, "log", "-1", "--format=%an") == "Dev"
    assert _git(agent, "symbolic-ref", "HEAD") == "refs/heads/neutral/room-a/agent-1"
    assert (agent / "landed.py").read_text() == "DONE = True\n"
    assert _git(agent, "status", "--porcelain=v1") == ""
    # The snapshot taken first still points at the work as it was.
    assert _git(agent, "rev-parse", _REF) == result["snapshot"]


def test_rebase_conflict_aborts_and_leaves_agent_unchanged(room):
    folder, agent = room
    _commit(agent, "app.py", "def run():\n    return 2\n", "agent edit")
    _commit(folder, "app.py", "def run():\n    return 3\n", "room edit")
    before = _state(agent)

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result == {
        "rebased": False,
        "conflicts": ["app.py"],
        "head": before[0],
        "snapshot": before[0],
    }
    assert _state(agent) == before
    assert (agent / "app.py").read_text() == "def run():\n    return 2\n"
    assert not (Path(_git(agent, "rev-parse", "--git-dir")) / "rebase-merge").exists()
    assert not (Path(_git(agent, "rev-parse", "--git-dir")) / "rebase-apply").exists()


def test_rebase_refuses_unknown_onto(room):
    _, agent = room
    before = _state(agent)
    with pytest.raises(RoomGitError, match="isn't in this repository"):
        asyncio.run(rebase_onto(agent, "no-such-branch", _REF))
    # A snapshot ref is not a room branch, even with the same short name.
    _git(agent, "update-ref", "refs/neutral/main", _git(agent, "rev-parse", "HEAD"))
    with pytest.raises(RoomGitError, match="isn't in this repository"):
        asyncio.run(rebase_onto(agent, "neutral/main", _REF))
    for bad in ("", "-x", "main..other", "a b"):
        with pytest.raises(RoomGitError, match="Invalid"):
            asyncio.run(rebase_onto(agent, bad, _REF))
    assert _state(agent) == before


def test_rebase_replays_uncommitted_work_onto_the_room_branch(room):
    folder, agent = room
    _commit(agent, "notes.py", "NOTE = 'agent'\n", "agent work")
    landed = _commit(folder, "landed.py", "DONE = True\n", "landed work")
    (agent / "app.py").write_text("def run():\n    return 9\n")
    (agent / "new.py").write_text("NEW = 1\n")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is True and result["conflicts"] == []
    assert _git(agent, "rev-parse", "HEAD") == result["head"]
    assert _git(agent, "rev-parse", "HEAD~1") == landed
    assert _git(agent, "log", "-1", "--format=%s") == "agent work"
    assert (agent / "landed.py").read_text() == "DONE = True\n"
    # The uncommitted work is uncommitted again, on top of the landed work.
    assert _git(agent, "status", "--porcelain=v1").splitlines() == ["M app.py", "?? new.py"]
    assert _git(agent, "diff", "--cached", "--name-only") == ""
    assert (agent / "app.py").read_text() == "def run():\n    return 9\n"
    assert _git(agent, "symbolic-ref", "HEAD") == "refs/heads/neutral/room-a/agent-1"
    assert _git(agent, "show", f"{result['snapshot']}:new.py") == "NEW = 1"


def test_rebase_moves_an_agent_whose_uncommitted_work_landed(room):
    folder, agent = room
    (agent / "app.py").write_text("def run():\n    return 9\n")
    (agent / "new.py").write_text("NEW = 1\n")
    saved = asyncio.run(snapshot(agent, "refs/neutral/room-a/land-input"))["commit"]
    # Land combined the agent's snapshot with another agent's work.
    _commit(folder, "other.py", "OTHER = 1\n", "other agent")
    _git(folder, "merge", "--no-ff", "-m", "combined", saved)
    landed = _git(folder, "rev-parse", "HEAD")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    # A later snapshot of the same tree is a new commit; the room still holds its work.
    assert result == {
        "rebased": True,
        "conflicts": [],
        "head": landed,
        "snapshot": result["snapshot"],
    }
    assert _git(agent, "rev-parse", f"{result['snapshot']}^{{tree}}") == _git(
        agent, "rev-parse", f"{saved}^{{tree}}"
    )
    assert _git(agent, "rev-parse", "HEAD") == landed
    assert _git(agent, "status", "--porcelain=v1") == ""
    assert (agent / "new.py").read_text() == "NEW = 1\n"
    assert (agent / "other.py").read_text() == "OTHER = 1\n"
    assert _git(agent, "rev-parse", "main") == landed


def test_landed_work_edited_again_on_the_room_branch_is_no_conflict(room):
    folder, agent = room
    (agent / "app.py").write_text("def run():\n    return 9\n")
    saved = asyncio.run(snapshot(agent, "refs/neutral/room-a/land-input"))["commit"]
    _git(folder, "merge", "--ff-only", saved)
    landed = _commit(folder, "app.py", "def run():\n    return 10\n", "room edits it again")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is True and result["head"] == landed
    assert (agent / "app.py").read_text() == "def run():\n    return 10\n"
    assert _git(agent, "status", "--porcelain=v1") == ""


def test_rebase_conflict_in_uncommitted_work_leaves_it_untouched(room):
    folder, agent = room
    _commit(folder, "app.py", "def run():\n    return 3\n", "room edit")
    (agent / "app.py").write_text("def run():\n    return 2\n")
    (agent / "new.py").write_text("NEW = 1\n")
    before = _state(agent)

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is False and result["conflicts"] == ["app.py"]
    assert result["head"] == before[0]
    assert _state(agent) == before
    assert (agent / "app.py").read_text() == "def run():\n    return 2\n"
    assert (agent / "new.py").read_text() == "NEW = 1\n"
    assert not _rebasing(agent)


def test_rebases_of_one_worktree_run_one_at_a_time(room, monkeypatch):
    folder, agent = room
    _commit(folder, "landed.py", "DONE = True\n", "landed work")
    (agent / "app.py").write_text("def run():\n    return 9\n")
    active, most = [0], [0]
    guard = threading.Lock()
    real = neutral_room_git._rebase_onto_sync

    def counted(*args):
        with guard:
            active[0] += 1
            most[0] = max(most[0], active[0])
        try:
            time.sleep(0.05)  # custom-lint: disable=sleep-then-assert -- widens the overlap window
            return real(*args)
        finally:
            with guard:
                active[0] -= 1

    monkeypatch.setattr(neutral_room_git, "_rebase_onto_sync", counted)

    async def both():
        return await asyncio.gather(*(rebase_onto(agent, "main", _REF) for _ in range(2)))

    first, second = asyncio.run(both())

    assert most[0] == 1
    assert first["rebased"] is True and second["rebased"] is True
    assert _git(agent, "status", "--porcelain=v1") == "M app.py"


def test_a_write_after_the_snapshot_is_never_reset_away(room, monkeypatch):
    folder, agent = room
    (agent / "app.py").write_text("def run():\n    return 9\n")
    saved = asyncio.run(snapshot(agent, "refs/neutral/room-a/land-input"))["commit"]
    _git(folder, "merge", "--ff-only", saved)
    real = neutral_room_git.snapshot

    async def then_write(*args, **kwargs):
        taken = await real(*args, **kwargs)
        # The agent keeps working while Zof moves it.
        (agent / "app.py").write_text("def run():\n    return 11\n")
        return taken

    monkeypatch.setattr(neutral_room_git, "snapshot", then_write)
    head = _git(agent, "rev-parse", "HEAD")

    with pytest.raises(RoomGitError, match="changed files while Zof was moving it"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert (agent / "app.py").read_text() == "def run():\n    return 11\n"
    assert _git(agent, "rev-parse", "HEAD") == head


def _failing_git(monkeypatch, fails):
    """Make the git call *fails* picks raise or fail after it ran, as a timeout would."""
    real = neutral_room_git._git_sync

    def git(args, cwd, **kwargs):
        done = real(args, cwd, **kwargs)
        if fails(args):
            raise RoomGitError("Git could not run on the agent's host.")
        return done

    monkeypatch.setattr(neutral_room_git, "_git_sync", git)


def test_a_timeout_mid_replay_undoes_the_rebase(room, monkeypatch):
    folder, agent = room
    _commit(agent, "notes.py", "NOTE = 'agent'\n", "agent work")
    _commit(folder, "app.py", "def run():\n    return 3\n", "room edit")
    (agent / "app.py").write_text("def run():\n    return 2\n")
    (agent / "new.py").write_text("NEW = 1\n")
    before = _state(agent)
    _failing_git(monkeypatch, lambda args: "--onto" in args)

    with pytest.raises(RoomGitError, match="Git could not run"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert _state(agent) == before
    assert (agent / "app.py").read_text() == "def run():\n    return 2\n"
    assert not _rebasing(agent)


def test_a_failed_return_to_uncommitted_work_is_undone_not_reported_as_moved(room, monkeypatch):
    folder, agent = room
    _commit(folder, "landed.py", "DONE = True\n", "landed work")
    (agent / "app.py").write_text("def run():\n    return 9\n")
    (agent / "new.py").write_text("NEW = 1\n")
    before = _state(agent)
    real = neutral_room_git._git_sync

    def git(args, cwd, **kwargs):
        if args[-1:] == ["HEAD~1"] and "reset" in args:
            return neutral_room_git._Result(1, "", "")
        return real(args, cwd, **kwargs)

    monkeypatch.setattr(neutral_room_git, "_git_sync", git)

    with pytest.raises(RoomGitError, match="Git couldn't move the agent onto main"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert _state(agent) == before
    assert (agent / "app.py").read_text() == "def run():\n    return 9\n"
    assert not (agent / "landed.py").exists()


def _write_then_rebase(monkeypatch, agent, *, fail_after):
    """Write to app.py as the rebase starts; with *fail_after*, then time out."""
    real = neutral_room_git._git_sync

    def git(args, cwd, **kwargs):
        if "--onto" not in args:
            return real(args, cwd, **kwargs)
        if not fail_after:
            (agent / "app.py").write_text("def run():\n    return 11\n")
        done = real(args, cwd, **kwargs)
        if fail_after:
            (agent / "app.py").write_text("def run():\n    return 11\n")
            raise RoomGitError("Git could not run on the agent's host.")
        return done

    monkeypatch.setattr(neutral_room_git, "_git_sync", git)


def test_a_write_that_stops_the_rebase_from_starting_is_kept(room, monkeypatch):
    folder, agent = room
    _commit(folder, "landed.py", "DONE = True\n", "landed work")
    (agent / "new.py").write_text("NEW = 1\n")
    head = _git(agent, "rev-parse", "HEAD")
    _write_then_rebase(monkeypatch, agent, fail_after=False)

    with pytest.raises(RoomGitError, match="Git couldn't move the agent onto main"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert (agent / "app.py").read_text() == "def run():\n    return 11\n"
    assert (agent / "new.py").read_text() == "NEW = 1\n"
    assert _git(agent, "rev-parse", "HEAD") == head
    assert not _rebasing(agent)


def test_a_write_during_the_replay_is_saved_and_named(room, monkeypatch):
    folder, agent = room
    _commit(folder, "landed.py", "DONE = True\n", "landed work")
    (agent / "new.py").write_text("NEW = 1\n")
    head = _git(agent, "rev-parse", "HEAD")
    _write_then_rebase(monkeypatch, agent, fail_after=True)

    with pytest.raises(
        RoomGitError, match=r"kept in Zof's undo copy of its work\. Nothing was lost"
    ):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert _git(agent, "show", f"{_REF}-undo:app.py") == "def run():\n    return 11"
    assert _git(agent, "show", f"{_REF}-undo:new.py") == "NEW = 1"
    assert _git(agent, "rev-parse", "HEAD") == head
    assert (agent / "new.py").read_text() == "NEW = 1\n"
    assert not _rebasing(agent)


def test_every_saved_undo_stays_in_the_reflog(room, monkeypatch):
    folder, agent = room
    _commit(folder, "landed.py", "DONE = True\n", "landed work")
    (agent / "new.py").write_text("NEW = 1\n")
    real = neutral_room_git._git_sync
    writes = iter(["return 11", "return 12"])

    def git(args, cwd, **kwargs):
        done = real(args, cwd, **kwargs)
        if "--onto" in args:
            (agent / "app.py").write_text(f"def run():\n    {next(writes)}\n")
            raise RoomGitError("Git could not run on the agent's host.")
        return done

    monkeypatch.setattr(neutral_room_git, "_git_sync", git)
    for _ in range(2):
        with pytest.raises(RoomGitError, match="undo copy"):
            asyncio.run(rebase_onto(agent, "main", _REF))

    assert _git(agent, "show", f"{_REF}-undo:app.py") == "def run():\n    return 12"
    assert _git(agent, "show", f"{_REF}-undo@{{1}}:app.py") == "def run():\n    return 11"


def test_files_git_leaves_for_a_conflict_are_not_a_late_write(room, monkeypatch):
    folder, agent = room
    _commit(agent, "lib", "agent file\n", "agent adds lib")
    (folder / "lib").mkdir()
    _commit(folder, "lib/a.py", "A = 1\n", "room adds lib/")
    head = _git(agent, "rev-parse", "HEAD")
    real = neutral_room_git._git_sync

    def git(args, cwd, **kwargs):
        done = real(args, cwd, **kwargs)
        if "--onto" in args:
            # Older Git leaves the clashing side as an untracked ``path~side`` file.
            (agent / "lib~HEAD").write_text("agent file\n")
        return done

    monkeypatch.setattr(neutral_room_git, "_git_sync", git)

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is False
    assert [path.partition("~")[0] for path in result["conflicts"]] == ["lib"]
    assert _git(agent, "rev-parse", "HEAD") == head
    assert not _rebasing(agent)


def test_an_undo_that_differs_only_in_conflicted_files_leaves_a_trace(room, caplog):
    folder, agent = room
    _commit(agent, "app.py", "def run():\n    return 2\n", "agent edit")
    _commit(folder, "app.py", "def run():\n    return 3\n", "room edit")

    with caplog.at_level("WARNING", logger=neutral_room_git.__name__):
        result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["conflicts"] == ["app.py"]
    assert "only in conflicted files" in caplog.text


def _rebasing(agent: Path) -> bool:
    git_dir = Path(_git(agent, "rev-parse", "--git-dir"))
    return (git_dir / "rebase-merge").exists() or (git_dir / "rebase-apply").exists()


def test_rebase_refuses_bad_snapshot_ref(room):
    _, agent = room
    with pytest.raises(RoomGitError, match="Invalid snapshot name"):
        asyncio.run(rebase_onto(agent, "main", "refs/heads/main"))


def test_the_runner_serves_rebase_for_its_session(room):
    folder, agent = room
    _commit(agent, "notes.py", "NOTE = 'agent'\n", "agent work")
    landed = _commit(folder, "landed.py", "DONE = True\n", "landed work")
    app = FastAPI()

    async def workspace_for(session_id):
        return str(agent) if session_id == "s1" else None

    register_neutral_room_routes(app, workspace_for, features=ROOM_ON)
    client = TestClient(app)
    url = "/v1/sessions/s1/neutral/rebase_onto"

    done = client.post(url, json={"onto": "main", "ref": _REF})
    assert done.status_code == 200
    assert done.json()["rebased"] is True
    assert _git(agent, "rev-parse", "HEAD~1") == landed

    for payload in ({"onto": "nope", "ref": _REF}, {"onto": ["main"], "ref": _REF}, {}):
        refused = client.post(url, json=payload)
        assert refused.status_code == 409
        assert refused.json()["error"] == "room_git"
    unknown = client.post(
        "/v1/sessions/s2/neutral/rebase_onto", json={"onto": "main", "ref": _REF}
    )
    assert unknown.status_code == 409


def test_rebase_refuses_to_overwrite_ignored_local_files(room):
    folder, agent = room
    _commit(folder, "build.log", "room\n", "room adds a file the agent ignores")
    exclude = Path(_git(agent, "rev-parse", "--git-path", "info/exclude"))
    exclude = exclude if exclude.is_absolute() else agent / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text("build.log\n")
    (agent / "build.log").write_text("local\n")
    before = _state(agent)

    with pytest.raises(RoomGitError, match=r"Git ignores: build\.log"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert _state(agent) == before
    assert (agent / "build.log").read_text() == "local\n"


def test_rebase_moves_no_other_branch(room):
    folder, agent = room
    first = _commit(agent, "notes.py", "NOTE = 1\n", "agent one")
    _commit(agent, "more.py", "MORE = 1\n", "agent two")
    _git(agent, "branch", "side", first)
    _git(agent, "config", "rebase.updateRefs", "true")
    _commit(folder, "landed.py", "DONE = True\n", "landed work")

    assert asyncio.run(rebase_onto(agent, "main", _REF))["rebased"] is True

    assert _git(agent, "rev-parse", "side") == first


def test_rebase_conflict_names_non_ascii_paths_plainly(room):
    folder, agent = room
    _commit(folder, "café.py", "A = 1\n", "room adds")
    _git(agent, "merge", "-q", "main")
    _commit(agent, "café.py", "A = 2\n", "agent edit")
    _commit(folder, "café.py", "A = 3\n", "room edit")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["conflicts"] == ["café.py"]


def _ignore(agent: Path, pattern: str) -> None:
    exclude = Path(_git(agent, "rev-parse", "--git-path", "info/exclude"))
    exclude = exclude if exclude.is_absolute() else agent / exclude
    exclude.parent.mkdir(parents=True, exist_ok=True)
    exclude.write_text(pattern + "\n")


def test_rebase_refuses_to_replace_an_ignored_file_where_the_room_adds_a_folder(room):
    folder, agent = room
    (folder / "out").mkdir()
    _commit(folder, "out/report.txt", "room\n", "room adds a folder")
    _ignore(agent, "out")
    (agent / "out").write_text("local\n")
    before = _state(agent)

    with pytest.raises(RoomGitError, match=r"Git ignores: out\b"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert _state(agent) == before
    assert (agent / "out").read_text() == "local\n"


def test_rebase_refuses_to_replace_an_ignored_folder_where_the_room_adds_a_file(room):
    folder, agent = room
    _commit(folder, "cache", "room\n", "room adds a file")
    _ignore(agent, "cache")
    (agent / "cache").mkdir()
    (agent / "cache" / "entry").write_text("local\n")

    with pytest.raises(RoomGitError, match=r"Git ignores: cache"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert (agent / "cache" / "entry").read_text() == "local\n"


def test_rebase_moves_onto_a_folder_that_replaces_a_tracked_file(room):
    folder, agent = room
    _commit(folder, "data", "old\n", "room adds a file")
    _git(agent, "merge", "-q", "main")
    _commit(agent, "notes.py", "NOTE = 1\n", "agent work")
    _git(folder, "rm", "-q", "data")
    (folder / "data").mkdir()
    _commit(folder, "data/new.txt", "new\n", "room turns it into a folder")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is True
    assert (agent / "data" / "new.txt").read_text() == "new\n"


def test_rebase_refuses_an_ignored_file_whose_name_is_not_utf8(room):
    folder, agent = room
    name = b"caf\xe9.log"
    try:
        fd = os.open(bytes(agent) + b"/" + name, os.O_CREAT | os.O_WRONLY)
    except OSError:
        pytest.skip("this filesystem only allows UTF-8 names")
    os.write(fd, b"local\n")
    os.close(fd)
    _ignore(agent, "*.log")
    blob = (
        subprocess.run(
            ["git", "hash-object", "-w", "--stdin"],
            cwd=folder,
            input=b"room\n",
            capture_output=True,
            check=True,
        )
        .stdout.decode()
        .strip()
    )
    subprocess.run(
        ["git", "update-index", "--add", "--cacheinfo", f"100644,{blob},".encode() + name],
        cwd=folder,
        check=True,
    )
    _git(folder, "commit", "-qm", "room adds a latin-1 name")

    with pytest.raises(RoomGitError, match="Git ignores"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    with open(bytes(agent) + b"/" + name, "rb") as kept:
        assert kept.read() == b"local\n"


def test_a_recorded_resolution_never_hides_the_conflict(room):
    folder, agent = room
    _commit(agent, "app.py", "def run():\n    return 2\n", "agent edit")
    _commit(folder, "app.py", "def run():\n    return 3\n", "room edit")
    _git(agent, "config", "rerere.enabled", "true")
    _git(agent, "config", "rerere.autoUpdate", "true")
    # Record a resolution for this exact conflict, then undo the attempt.
    subprocess.run(["git", "rebase", "main"], cwd=agent, capture_output=True, check=False)
    (agent / "app.py").write_text("def run():\n    return 4\n")
    _git(agent, "rerere")
    _git(agent, "rebase", "--abort")
    before = _state(agent)

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is False and result["conflicts"] == ["app.py"]
    assert _state(agent) == before


def _skip_unless_case_insensitive(agent: Path) -> None:
    # Unset (exit 1) on a case-sensitive filesystem, which also means skip.
    found = subprocess.run(
        ["git", "config", "--bool", "core.ignorecase"],
        cwd=agent,
        check=False,
        capture_output=True,
        text=True,
    )
    if found.stdout.strip() != "true":
        pytest.skip("needs a case-insensitive filesystem")


def test_rebase_takes_a_tracked_file_in_another_case_as_its_own(room):
    folder, agent = room
    _skip_unless_case_insensitive(agent)
    _commit(agent, "readme", "agent\n", "agent adds readme")
    _commit(folder, "README", "room\n", "room adds README")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    # Git settles the clash itself; the guard only refuses for untracked local files.
    assert set(result) >= {"rebased", "conflicts"}


def test_rebase_still_refuses_an_ignored_file_in_another_case(room):
    folder, agent = room
    _skip_unless_case_insensitive(agent)
    _commit(folder, "README", "room\n", "room adds README")
    _ignore(agent, "readme")
    (agent / "readme").write_text("local\n")

    with pytest.raises(RoomGitError, match=r"Git ignores: README"):
        asyncio.run(rebase_onto(agent, "main", _REF))

    assert (agent / "readme").read_text() == "local\n"


def test_rebase_moves_an_agent_whose_work_landed_squashed_with_others(room):
    folder, agent = room
    (agent / "app.py").write_text("def run():\n    return 9\n")
    saved = asyncio.run(snapshot(agent, "refs/neutral/room-a/land-input"))["commit"]
    head = _git(folder, "rev-parse", "HEAD")
    _git(folder, "checkout", "-q", "-b", "other")
    _commit(folder, "other.py", "OTHER = 1\n", "other agent")
    _git(folder, "merge", "--no-ff", "-m", "combined", saved)
    combined = _git(folder, "rev-parse", "HEAD")
    _git(folder, "checkout", "-q", "main")
    asyncio.run(
        neutral_room_git.land(folder, folder, combined, head, message="Land the room's work")
    )
    # The room edits the agent's line again after the one-commit Land.
    landed = _commit(folder, "app.py", "def run():\n    return 10\n", "room edits it again")

    result = asyncio.run(rebase_onto(agent, "main", _REF))

    assert result["rebased"] is True and result["head"] == landed
    assert (agent / "app.py").read_text() == "def run():\n    return 10\n"
    assert _git(agent, "status", "--porcelain=v1") == ""
