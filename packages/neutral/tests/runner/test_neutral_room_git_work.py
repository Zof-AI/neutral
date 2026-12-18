"""What each agent's copy changes since it last met the room's folder."""

import asyncio
import subprocess
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from zof_neutral.runner.neutral_room_git import (
    RoomGitError,
    combine,
    land,
    rebase_onto,
    register_neutral_room_routes,
    room_work,
    snapshot,
)
from zof_neutral.server.feature_flags import Feature, FeatureFlags

AUTHOR = {"name": "Claude Code", "email": "claude@neutral.invalid"}
ROOM_ON = FeatureFlags(frozenset({Feature.ROOM_COLLABORATION}))


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def room(tmp_path):
    """A room folder on a feature branch, ahead of main, with two agents' worktrees."""
    folder = tmp_path / "room"
    folder.mkdir()
    _git(folder, "init", "-b", "main")
    _git(folder, "config", "user.email", "dev@example.com")
    _git(folder, "config", "user.name", "Dev")
    (folder / "pay.py").write_text("one\ntwo\n")
    (folder / "old.py").write_text("x\n")
    _git(folder, "add", ".")
    _git(folder, "commit", "-m", "start")
    _git(folder, "checkout", "-b", "feature")
    (folder / "earlier.py").write_text("not the agents' work\n")
    _git(folder, "add", ".")
    _git(folder, "commit", "-m", "earlier")
    for key in ("claude", "codex"):
        _git(folder, "worktree", "add", "-b", f"neutral/r/{key}", str(tmp_path / key))
    return folder, tmp_path / "claude", tmp_path / "codex"


def _snap(tree: Path, key: str) -> str:
    return asyncio.run(snapshot(tree, f"refs/neutral/r/{key}"))["commit"]


def _work(tree: Path, commits: dict[str, str], folder: Path, base: str = "") -> dict:
    return asyncio.run(room_work(tree, "r", commits, str(folder), base))["work"]


def test_work_lists_committed_and_unsaved_files_only_since_the_room(room):
    folder, claude, _ = room
    (claude / "pay.py").write_text("one\ntwo\nthree\n")
    _git(claude, "commit", "-am", "three")
    (claude / "odd é\tname.py").write_text("new\n")
    (claude / "old.py").unlink()
    (claude / "logo.bin").write_bytes(bytes(range(256)))

    work = _work(claude, {"claude": _snap(claude, "claude")}, folder)["claude"]

    assert work["base"] == _git(folder, "rev-parse", "HEAD")
    assert work["more"] == 0
    assert {f["path"]: (f["change"], f["additions"], f["deletions"]) for f in work["files"]} == {
        "pay.py": ("modified", 1, 0),
        "odd é\tname.py": ("added", 1, 0),
        "old.py": ("deleted", 0, 1),
        "logo.bin": ("added", None, None),
    }
    versions = {f["path"]: f["version"] for f in work["files"]}
    assert versions["pay.py"] == _git(claude, "hash-object", "pay.py")
    assert set(versions["old.py"]) == {"0"}


def test_one_awake_copy_reads_every_agents_work(room):
    folder, claude, codex = room
    (claude / "pay.py").write_text("claude\n")
    (codex / "pay.py").write_text("codex\n")
    commits = {"claude": _snap(claude, "claude"), "codex": _snap(codex, "codex")}

    work = _work(codex, commits, folder)

    assert [f["path"] for f in work["claude"]["files"]] == ["pay.py"]
    assert [f["path"] for f in work["codex"]["files"]] == ["pay.py"]


def test_landed_work_is_no_longer_an_agents_change(room):
    folder, claude, codex = room
    (claude / "pay.py").write_text("landed\n")
    commits = {"claude": _snap(claude, "claude"), "codex": _snap(codex, "codex")}
    merged = asyncio.run(combine(claude, list(commits.values())))["commit"]
    asyncio.run(land(folder, folder, merged, _git(folder, "rev-parse", "HEAD")))

    work = _work(claude, commits, folder)

    assert work["claude"]["files"] == []
    assert work["codex"]["files"] == []


def test_after_a_land_only_newer_edits_count_until_the_agent_moves_onto_it(room):
    folder, claude, codex = room
    (claude / "pay.py").write_text("landed\n")
    (codex / "codex.py").write_text("landed too\n")
    commits = {"claude": _snap(claude, "claude"), "codex": _snap(codex, "codex")}
    merged = asyncio.run(combine(claude, list(commits.values())))["commit"]
    asyncio.run(land(folder, folder, merged, _git(folder, "rev-parse", "HEAD")))

    # A later read is a new commit of the same files, and then one with a newer edit.
    read = asyncio.run(snapshot(claude, "refs/neutral/view/r/claude", AUTHOR))["commit"]
    assert read != commits["claude"]
    assert _work(claude, {"claude": read}, folder)["claude"]["files"] == []
    (claude / "late.py").write_text("late\n")
    read = asyncio.run(snapshot(claude, "refs/neutral/view/r/claude", AUTHOR))["commit"]
    assert [f["path"] for f in _work(claude, {"claude": read}, folder)["claude"]["files"]] == [
        "late.py"
    ]

    # Once moved onto the landed work, the other agent's landed files aren't its own.
    asyncio.run(rebase_onto(claude, merged, "refs/neutral/r/claude"))
    read = asyncio.run(snapshot(claude, "refs/neutral/view/r/claude", AUTHOR))["commit"]
    assert [f["path"] for f in _work(claude, {"claude": read}, folder)["claude"]["files"]] == [
        "late.py"
    ]


def test_the_rooms_base_branch_counts_as_a_start(room):
    folder, claude, _ = room
    _git(folder, "checkout", "main")
    _git(claude, "reset", "--hard", "feature")
    (claude / "pay.py").write_text("mine\n")

    work = _work(claude, {"claude": _snap(claude, "claude")}, folder, "feature")["claude"]

    assert [f["path"] for f in work["files"]] == ["pay.py"]


def test_an_unrelated_start_is_an_error_not_the_whole_repository(room, tmp_path):
    _, claude, _ = room
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-b", "main")
    _git(
        other, "-c", "user.name=Dev", "-c", "user.email=dev@example.com",
        "commit", "--allow-empty", "-m", "elsewhere",
    )  # fmt: skip

    work = _work(claude, {"claude": _snap(claude, "claude")}, other)

    assert set(work["claude"]) == {"error"}


@pytest.mark.parametrize(
    ("commits", "base"),
    [
        ({}, ""),
        (None, ""),
        ({"claude": "HEAD"}, ""),
        ({"../x": "a" * 40}, ""),
        ({"claude": "a" * 40}, "--upload-pack=x"),
    ],
)
def test_bad_input_is_refused(room, commits, base):
    folder, claude, _ = room
    with pytest.raises(RoomGitError):
        asyncio.run(room_work(claude, "r", commits, str(folder), base))


def test_route_serves_the_session_and_is_off_without_collaboration(room):
    folder, claude, _ = room
    commit = _snap(claude, "claude")

    async def workspace_for(session_id):
        return str(claude)

    body = {"room": "r", "commits": {"claude": commit}, "folder": str(folder)}
    for features, status in ((ROOM_ON, 200), (FeatureFlags(), 409)):
        app = FastAPI()
        register_neutral_room_routes(app, workspace_for, features=features)
        answer = TestClient(app).post("/v1/sessions/s/neutral/room_work", json=body)
        assert answer.status_code == status, answer.text
